import httpx

from scraper import (
    YOUTUBE_ARTICLE_ID,
    ScrapeStatus,
    scrape,
    select_article_ids,
    to_markdown,
)


def article(i, title="Add a Video", body="<h2>Steps</h2><p>Go.</p>"):
    return {
        "id": i,
        "title": title,
        "body": body,
        "draft": False,
        "html_url": f"https://support.optisigns.com/hc/en-us/articles/{i}",
    }


def client_for(*pages):
    def handler(request):
        n = int(request.url.params.get("page", 1))
        next_page = f"https://x.test/a?page={n + 1}" if n < len(pages) else None
        return httpx.Response(
            200, json={"articles": pages[n - 1], "next_page": next_page}
        )

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_keeps_links_headings_code_and_drops_noise():
    md = to_markdown(
        '<nav>menu</nav><h2>Setup</h2><a href="/hc/en-us/a">rel</a>'
        '<pre><code class="language-bash">ls -l\n</code></pre><script>x()</script>'
        '<iframe src="https://youtube.com/embed/1"></iframe>'
    )
    assert "## Setup" in md and "[rel](/hc/en-us/a)" in md and "```bash\nls -l" in md
    assert "[Embedded video](https://youtube.com/embed/1)" in md
    assert "menu" not in md and "x()" not in md
    assert "[rel](/hc/en-us/a)" in md


def test_removes_undefined_links_but_keeps_anchor_text():
    md = to_markdown(
        '<p>See <a href="https://support.optisigns.com/hc/en-us/articles/undefined#steps">the steps</a>.</p>'
    )
    assert "See the steps." in md
    assert "undefined" not in md


def test_paginates_and_is_deterministic(tmp_path):
    pages = ([article(1)], [article(2)])
    first = scrape(tmp_path, client_for(*pages))
    second = scrape(tmp_path, client_for(*pages))
    assert [d.sha256 for d in first] == [d.sha256 for d in second]
    assert all(d.status is ScrapeStatus.FRESH for d in first + second)
    assert len(list(tmp_path.glob("*.md"))) == 2


def test_selection_is_numeric_unique_and_stable_across_page_order():
    ids = [100, 9, 2, 9, YOUTUBE_ARTICLE_ID, 11]
    assert select_article_ids(ids, 1) == [YOUTUBE_ARTICLE_ID]
    assert (
        select_article_ids(ids, 3)
        == select_article_ids(reversed(ids), 3)
        == [
            2,
            9,
            YOUTUBE_ARTICLE_ID,
        ]
    )
    assert select_article_ids(ids, None) == [2, 9, 11, 100, YOUTUBE_ARTICLE_ID]
    assert select_article_ids([YOUTUBE_ARTICLE_ID, YOUTUBE_ARTICLE_ID + 1], 2) == [
        YOUTUBE_ARTICLE_ID,
        YOUTUBE_ARTICLE_ID + 1,
    ]


def test_missing_youtube_is_fetched_directly_within_limit(tmp_path):
    def handler(request):
        if request.url.path.endswith("/articles.json"):
            return httpx.Response(200, json={"articles": [article(10), article(2)]})
        assert request.url.path.endswith(f"/articles/{YOUTUBE_ARTICLE_ID}.json")
        return httpx.Response(200, json={"article": article(YOUTUBE_ARTICLE_ID)})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        outcomes = scrape(tmp_path, client, limit=2)
    assert [o.article_id for o in outcomes] == [2, YOUTUBE_ARTICLE_ID]
    assert all(o.status is ScrapeStatus.FRESH for o in outcomes)


def test_html_fallback_then_last_good_copy(tmp_path):
    def client(page_status):
        def handler(request):
            if "api" in request.url.path:
                return httpx.Response(200, json={"articles": [article(1, body="")]})
            return httpx.Response(
                page_status,
                text='<nav>menu</nav><div class="article-body"><p>From page</p></div>',
            )

        return httpx.Client(transport=httpx.MockTransport(handler))

    [first] = scrape(tmp_path, client(200))
    assert first.status is ScrapeStatus.FRESH
    assert first.path.name == "1.md" and "From page" in first.path.read_text()
    [kept] = scrape(tmp_path, client(404))
    assert kept.status is ScrapeStatus.REUSED
    assert kept.sha256 == first.sha256


def test_error_keywords_are_not_rejected_but_exact_error_page_is():
    from scraper import validate_body

    assert validate_body(
        "Cloudflare may block the connection; check the error message."
    )
    assert not validate_body("Access denied")


def test_failed_refresh_is_reported_without_marking_old_file_fresh(tmp_path):
    from scraper import save

    prior = tmp_path / "1.md"
    prior.write_text(
        "# Add a Video\n\nArticle URL: https://support.optisigns.com/hc/en-us/articles/1\n\nUseful old content.\n"
    )
    bad = article(1, title="", body="")
    outcome = save(bad, tmp_path, client_for([]))
    assert outcome.status is ScrapeStatus.FAILED
    assert prior.read_text().endswith("Useful old content.\n")


def test_preserves_lists_images_and_code_blank_lines():
    md = to_markdown(
        '<ul><li>one</li></ul><table><tr><td><img src="/a.png" alt="A"></td></tr></table>'
        '<h3><img src="/b.png" alt="B"></h3><pre>x\n\n\n\ny</pre>'
    )
    assert "- one" in md and "![A](/a.png)" in md and "![B](/b.png)" in md
    assert "x\n\n\n\ny" in md
