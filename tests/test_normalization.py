from normalization import content_fingerprint, normalize_markdown


def test_normalizes_outer_text_and_line_endings_without_reflowing_code():
    source = "# Title\r\n\r\nText  \r\n\r\n\r\n```text\r\nkeep  spaces\r\n\r\n```\r\n"
    result = normalize_markdown(source)
    assert result == "# Title\n\nText\n\n```text\nkeep  spaces\n\n```\n"


def test_removes_undefined_link_and_preserves_anchor_text():
    result = normalize_markdown(
        "See [this step](https://support.optisigns.com/hc/en-us/articles/undefined#go)."
    )
    assert result == "See this step.\n"


def test_preserves_indented_code_whitespace():
    result = normalize_markdown("Before\n\n    command  \n\n    output\n\nAfter\n")
    assert result == "Before\n\n    command  \n\n    output\n\nAfter\n"


def test_preserves_hard_breaks_and_unmodified_code():
    source = "First  \nSecond\n\n~~~md\n[a](/articles/undefined)\xa0 \n~~~\n"
    assert normalize_markdown(source) == source


def test_fingerprint_is_stable_and_configuration_sensitive():
    args = {
        "chunking_config": {"max_words": 449},
        "indexing_config": {"max_tokens": 512, "overlap": 0},
    }
    assert content_fingerprint("# T\r\n", **args) == content_fingerprint(
        "# T\n", **args
    )
    changed = {**args, "indexing_config": {"max_tokens": 512, "overlap": 1}}
    assert content_fingerprint("# T\n", **args) != content_fingerprint(
        "# T\n", **changed
    )
