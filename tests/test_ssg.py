import http.server
import os
import threading
import urllib.request
import xml.etree.ElementTree as ET

import pytest

from ssg.build import build_site
from ssg.config import ConfigError, load_config
from ssg.content import ContentError, load_page, load_pages, parse_front_matter
from ssg.feed import render_rss
from ssg.highlight import highlight as highlight_code, supported_languages
from ssg.markdown import render as render_markdown
from ssg.paginate import paginate, paged_filename, pagination_links
from ssg.render import apply_template
from ssg.sitemap import render_sitemap
from ssg.tags import group_by_tag, parse_tags, slugify_tag
from ssg.watch import scan_signature, watch_loop


def test_parse_front_matter_basic():
    text = "---\ntitle: Hi\ndate: 2026-01-01\n---\nbody text\n"
    meta, body = parse_front_matter(text)
    assert meta == {"title": "Hi", "date": "2026-01-01"}
    assert body == "body text"


def test_parse_front_matter_none():
    meta, body = parse_front_matter("just a body, no front matter")
    assert meta == {}
    assert body == "just a body, no front matter"


def test_parse_front_matter_unterminated():
    with pytest.raises(ContentError):
        parse_front_matter("---\ntitle: Hi\nno closing delimiter\n")


def test_load_page(tmp_path):
    p = tmp_path / "my-post.md"
    p.write_text("---\ntitle: My Post\n---\nHello.\n")
    page = load_page(str(p))
    assert page["title"] == "My Post"
    assert page["slug"] == "my-post"
    assert page["body"] == "Hello."


def test_load_page_defaults_title_to_slug(tmp_path):
    p = tmp_path / "untitled.md"
    p.write_text("no front matter here")
    page = load_page(str(p))
    assert page["title"] == "untitled"
    assert page["slug"] == "untitled"


def test_load_pages_recursive(tmp_path):
    (tmp_path / "posts").mkdir()
    (tmp_path / "posts" / "a.md").write_text("---\ntitle: A\n---\nbody")
    (tmp_path / "b.md").write_text("---\ntitle: B\n---\nbody")
    (tmp_path / "notes.txt").write_text("ignored, not markdown")
    pages = load_pages(str(tmp_path))
    titles = sorted(p["title"] for p in pages)
    assert titles == ["A", "B"]


def test_markdown_headers_and_paragraph():
    html = render_markdown("# Title\n\nA paragraph.")
    assert "<h1>Title</h1>" in html
    assert "<p>A paragraph.</p>" in html


def test_markdown_list():
    html = render_markdown("- one\n- two\n")
    assert "<ul>" in html
    assert "<li>one</li>" in html
    assert "<li>two</li>" in html


def test_markdown_inline_formatting():
    html = render_markdown("**bold** and *italic* and `code` and [x](http://y)")
    assert "<strong>bold</strong>" in html
    assert "<em>italic</em>" in html
    assert "<code>code</code>" in html
    assert '<a href="http://y">x</a>' in html


def test_markdown_code_block():
    html = render_markdown("```\ndef f():\n    pass\n```")
    assert "<pre><code>" in html
    assert "def f():" in html


def test_markdown_escapes_html():
    html = render_markdown("<script>alert(1)</script>")
    assert "<script>" not in html
    assert "&lt;script&gt;" in html


def test_markdown_table_basic():
    html = render_markdown("| a | b |\n| --- | --- |\n| 1 | 2 |\n")
    assert "<table>" in html
    assert "<thead><tr><th>a</th><th>b</th></tr></thead>" in html
    assert "<tr><td>1</td><td>2</td></tr>" in html


def test_markdown_table_alignment():
    html = render_markdown("| a | b | c |\n| :-- | :-: | --: |\n| 1 | 2 | 3 |\n")
    assert '<th style="text-align: left">a</th>' in html
    assert '<th style="text-align: center">b</th>' in html
    assert '<th style="text-align: right">c</th>' in html


def test_markdown_table_without_outer_pipes():
    html = render_markdown("a | b\n--- | ---\n1 | 2\n")
    assert "<th>a</th><th>b</th>" in html
    assert "<td>1</td><td>2</td>" in html


def test_markdown_malformed_table_falls_back_to_paragraph():
    html = render_markdown("| a | b |\nnot a separator line\n")
    assert "<table>" not in html
    assert "<p>" in html


def test_markdown_blockquote():
    html = render_markdown("> a quoted line\n> continues here\n")
    assert "<blockquote><p>a quoted line continues here</p></blockquote>" in html


def test_markdown_blockquote_inline_formatting():
    html = render_markdown("> **bold** quote\n")
    assert "<blockquote><p><strong>bold</strong> quote</p></blockquote>" in html


def test_markdown_blockquote_without_space():
    html = render_markdown(">no space after marker\n")
    assert "<blockquote><p>no space after marker</p></blockquote>" in html


def test_markdown_nested_blockquote_stays_flat():
    html = render_markdown("> outer\n>> inner\n")
    assert "<blockquote><p>outer &gt; inner</p></blockquote>" in html


def test_markdown_blockquote_ends_paragraph():
    html = render_markdown("> quoted\n\nnormal paragraph\n")
    assert "<blockquote>" in html
    assert "<p>normal paragraph</p>" in html


def test_markdown_nested_list():
    html = render_markdown("- top\n  - nested\n  - nested2\n- top2\n")
    assert html.count("<ul>") == 2
    assert html.count("</ul>") == 2
    assert "<li>nested</li>" in html
    assert "<li>top2</li>" in html
    assert "<li>top<ul>" in html.replace("\n", "")


def test_markdown_deeply_nested_list_dedent():
    html = render_markdown(
        "- a\n"
        "  - b\n"
        "    - c\n"
        "- d\n"
    )
    assert html.count("<ul>") == 3
    assert "<li>c</li>" in html
    assert "<li>d</li>" in html


def test_markdown_list_inconsistent_indentation_degrades_gracefully():
    html = render_markdown("- top\n   - odd-indent\n- top2\n")
    assert "<ul>" in html
    assert "<li>odd-indent</li>" in html
    assert "<li>top2</li>" in html


def test_apply_template_fills_known_keys():
    out = apply_template("<h1>{{ title }}</h1>{{ content }}", {"title": "T", "content": "C"})
    assert out == "<h1>T</h1>C"


def test_apply_template_missing_key_is_blank():
    out = apply_template("[{{ missing }}]", {})
    assert out == "[]"


def test_build_site_writes_pages_and_index(tmp_path):
    content_dir = tmp_path / "content"
    content_dir.mkdir()
    (content_dir / "one.md").write_text("---\ntitle: One\ndate: 2026-01-01\n---\nBody one.\n")
    (content_dir / "two.md").write_text("---\ntitle: Two\ndate: 2026-02-01\n---\nBody two.\n")
    templates_dir = tmp_path / "templates"
    output_dir = tmp_path / "_build"

    pages = build_site(str(content_dir), str(templates_dir), str(output_dir), None, "Test Site")

    assert len(pages) == 2
    assert pages[0]["title"] == "Two"  # newer date sorts first
    assert (output_dir / "one.html").exists()
    assert (output_dir / "two.html").exists()
    index_html = (output_dir / "index.html").read_text()
    assert "Test Site" in index_html
    assert "two.html" in index_html
    assert "one.html" in index_html


def test_build_site_copies_static(tmp_path):
    content_dir = tmp_path / "content"
    content_dir.mkdir()
    (content_dir / "a.md").write_text("---\ntitle: A\n---\nbody")
    static_dir = tmp_path / "static"
    static_dir.mkdir()
    (static_dir / "style.css").write_text("body {}")
    output_dir = tmp_path / "_build"

    build_site(str(content_dir), str(tmp_path / "templates"), str(output_dir), str(static_dir), "S")

    assert (output_dir / "static" / "style.css").read_text() == "body {}"


def test_build_site_writes_default_style_when_no_static_dir(tmp_path):
    content_dir = tmp_path / "content"
    content_dir.mkdir()
    (content_dir / "a.md").write_text("---\ntitle: A\n---\nbody")
    output_dir = tmp_path / "_build"

    build_site(str(content_dir), str(tmp_path / "templates"), str(output_dir), None, "S")

    style_path = output_dir / "static" / "style.css"
    assert style_path.exists()
    css = style_path.read_text()
    assert "font-family" in css
    assert "pre" in css
    # default templates link to it
    page_html = (output_dir / "a.html").read_text()
    assert 'href="static/style.css"' in page_html


def test_build_site_uses_custom_template(tmp_path):
    content_dir = tmp_path / "content"
    content_dir.mkdir()
    (content_dir / "a.md").write_text("---\ntitle: A\n---\nbody")
    templates_dir = tmp_path / "templates"
    templates_dir.mkdir()
    (templates_dir / "page.html").write_text("CUSTOM:{{ title }}:{{ content }}")
    output_dir = tmp_path / "_build"

    build_site(str(content_dir), str(templates_dir), str(output_dir), None, "S")

    out = (output_dir / "a.html").read_text()
    assert out.startswith("CUSTOM:A:")


def test_build_site_writes_default_404(tmp_path):
    content_dir = tmp_path / "content"
    content_dir.mkdir()
    (content_dir / "a.md").write_text("---\ntitle: A\n---\nbody")
    output_dir = tmp_path / "_build"

    build_site(str(content_dir), str(tmp_path / "templates"), str(output_dir), None, "My Blog")

    not_found_path = output_dir / "404.html"
    assert not_found_path.exists()
    html = not_found_path.read_text()
    assert "not found" in html.lower()
    assert 'href="index.html"' in html


def test_build_site_uses_custom_404_template(tmp_path):
    content_dir = tmp_path / "content"
    content_dir.mkdir()
    (content_dir / "a.md").write_text("---\ntitle: A\n---\nbody")
    templates_dir = tmp_path / "templates"
    templates_dir.mkdir()
    (templates_dir / "404.html").write_text("CUSTOM 404 for {{ title }}")
    output_dir = tmp_path / "_build"

    build_site(str(content_dir), str(templates_dir), str(output_dir), None, "My Blog")

    assert (output_dir / "404.html").read_text() == "CUSTOM 404 for My Blog"


def test_serve_returns_404_html_with_not_found_status(tmp_path):
    import functools
    import urllib.error

    from ssg.__main__ import NotFoundAwareHandler

    content_dir = tmp_path / "content"
    content_dir.mkdir()
    (content_dir / "a.md").write_text("---\ntitle: A\n---\nbody")
    output_dir = tmp_path / "_build"
    build_site(str(content_dir), str(tmp_path / "templates"), str(output_dir), None, "My Blog")

    handler = functools.partial(NotFoundAwareHandler, directory=str(output_dir))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{server.server_port}/nope.html", timeout=5)
            assert False, "expected a 404"
        except urllib.error.HTTPError as e:
            assert e.code == 404
            body = e.read().decode("utf-8")
            assert "not found" in body.lower()

        # a real page still serves normally
        resp = urllib.request.urlopen(f"http://127.0.0.1:{server.server_port}/a.html", timeout=5)
        assert resp.status == 200
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_cli_build_and_new(tmp_path):
    from ssg.__main__ import build_parser

    site_dir = tmp_path / "site"
    parser = build_parser()

    args = parser.parse_args(["--site", str(site_dir), "new", "My New Post"])
    assert args.func(args) == 0
    assert (site_dir / "content" / "posts" / "my-new-post.md").exists()

    args = parser.parse_args(["--site", str(site_dir), "build"])
    assert args.func(args) == 0
    assert (site_dir / "_build" / "my-new-post.html").exists()


def test_cli_new_refuses_duplicate(tmp_path):
    from ssg.__main__ import build_parser

    site_dir = tmp_path / "site"
    parser = build_parser()
    args = parser.parse_args(["--site", str(site_dir), "new", "Dup"])
    args.func(args)
    args2 = parser.parse_args(["--site", str(site_dir), "new", "Dup"])
    assert args2.func(args2) == 1


def test_cli_build_missing_content_dir(tmp_path, capsys):
    from ssg.__main__ import build_parser

    site_dir = tmp_path / "empty-site"
    parser = build_parser()
    args = parser.parse_args(["--site", str(site_dir), "build"])
    assert args.func(args) == 1


def test_render_rss_basic():
    pages = [
        {"slug": "two", "title": "Two", "date": "2026-02-01"},
        {"slug": "one", "title": "One", "date": "2026-01-01"},
    ]
    xml = render_rss(pages, "My Site", "http://example.com")
    assert "<title>My Site</title>" in xml
    assert "<link>http://example.com</link>" in xml
    assert "<link>http://example.com/two.html</link>" in xml
    assert "<link>http://example.com/one.html</link>" in xml
    # newest-first order preserved as given
    assert xml.index("two.html") < xml.index("one.html")
    assert "<pubDate>" in xml


def test_render_rss_trailing_slash_base_url():
    pages = [{"slug": "a", "title": "A", "date": "2026-01-01"}]
    xml = render_rss(pages, "S", "http://example.com/")
    assert "<link>http://example.com/a.html</link>" in xml


def test_render_rss_escapes_title():
    pages = [{"slug": "a", "title": "A & B <tag>", "date": "2026-01-01"}]
    xml = render_rss(pages, "S", "http://example.com")
    assert "A &amp; B &lt;tag&gt;" in xml
    assert "<tag>" not in xml


def test_render_rss_missing_date_omits_pubdate():
    pages = [{"slug": "a", "title": "A"}]
    xml = render_rss(pages, "S", "http://example.com")
    assert "<pubDate>" not in xml
    assert "<link>http://example.com/a.html</link>" in xml


def test_build_site_writes_feed_when_base_url_given(tmp_path):
    content_dir = tmp_path / "content"
    content_dir.mkdir()
    (content_dir / "a.md").write_text("---\ntitle: A\ndate: 2026-01-01\n---\nbody")
    output_dir = tmp_path / "_build"

    build_site(str(content_dir), str(tmp_path / "templates"), str(output_dir), None, "S",
               base_url="http://example.com")

    feed_path = output_dir / "feed.xml"
    assert feed_path.exists()
    assert "http://example.com/a.html" in feed_path.read_text()


def test_build_site_skips_feed_without_base_url(tmp_path):
    content_dir = tmp_path / "content"
    content_dir.mkdir()
    (content_dir / "a.md").write_text("---\ntitle: A\n---\nbody")
    output_dir = tmp_path / "_build"

    build_site(str(content_dir), str(tmp_path / "templates"), str(output_dir), None, "S")

    assert not (output_dir / "feed.xml").exists()


def test_render_sitemap_well_formed():
    pages = [
        {"slug": "two", "title": "Two", "date": "2026-02-01"},
        {"slug": "one", "title": "One", "date": "2026-01-01"},
    ]
    xml = render_sitemap(pages, "http://example.com")
    root = ET.fromstring(xml)
    ns = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
    locs = [el.text for el in root.findall(f"{ns}url/{ns}loc")]
    assert locs == ["http://example.com/two.html", "http://example.com/one.html"]


def test_render_sitemap_lastmod_present_when_date_set():
    pages = [{"slug": "a", "title": "A", "date": "2026-01-01"}]
    xml = render_sitemap(pages, "http://example.com")
    assert "<lastmod>2026-01-01</lastmod>" in xml


def test_render_sitemap_lastmod_absent_without_date():
    pages = [{"slug": "a", "title": "A"}]
    xml = render_sitemap(pages, "http://example.com")
    assert "<lastmod>" not in xml
    assert "<loc>http://example.com/a.html</loc>" in xml


def test_render_sitemap_trailing_slash_base_url():
    pages = [{"slug": "a", "title": "A"}]
    xml = render_sitemap(pages, "http://example.com/")
    assert "<loc>http://example.com/a.html</loc>" in xml


def test_build_site_writes_sitemap_when_base_url_given(tmp_path):
    content_dir = tmp_path / "content"
    content_dir.mkdir()
    (content_dir / "a.md").write_text("---\ntitle: A\ndate: 2026-01-01\n---\nbody")
    output_dir = tmp_path / "_build"

    build_site(str(content_dir), str(tmp_path / "templates"), str(output_dir), None, "S",
               base_url="http://example.com")

    sitemap_path = output_dir / "sitemap.xml"
    assert sitemap_path.exists()
    assert "http://example.com/a.html" in sitemap_path.read_text()


def test_build_site_skips_sitemap_without_base_url(tmp_path):
    content_dir = tmp_path / "content"
    content_dir.mkdir()
    (content_dir / "a.md").write_text("---\ntitle: A\n---\nbody")
    output_dir = tmp_path / "_build"

    build_site(str(content_dir), str(tmp_path / "templates"), str(output_dir), None, "S")

    assert not (output_dir / "sitemap.xml").exists()


def test_cli_build_with_base_url_writes_feed(tmp_path):
    from ssg.__main__ import build_parser

    site_dir = tmp_path / "site"
    parser = build_parser()
    new_args = parser.parse_args(["--site", str(site_dir), "new", "My Post"])
    new_args.func(new_args)
    args = parser.parse_args(["--site", str(site_dir), "--base-url", "http://example.com", "build"])
    assert args.func(args) == 0


def test_build_site_excludes_draft_by_default(tmp_path):
    content_dir = tmp_path / "content"
    content_dir.mkdir()
    (content_dir / "a.md").write_text("---\ntitle: A\ndate: 2026-01-01\n---\npublished")
    (content_dir / "b.md").write_text("---\ntitle: B\ndate: 2026-02-01\ndraft: true\n---\nsecret")
    output_dir = tmp_path / "_build"

    pages = build_site(str(content_dir), str(tmp_path / "templates"), str(output_dir), None, "S")

    assert len(pages) == 1
    assert pages[0]["title"] == "A"
    assert (output_dir / "a.html").exists()
    assert not (output_dir / "b.html").exists()
    assert "b.html" not in (output_dir / "index.html").read_text()


def test_build_site_includes_draft_when_requested(tmp_path):
    content_dir = tmp_path / "content"
    content_dir.mkdir()
    (content_dir / "a.md").write_text("---\ntitle: A\n---\npublished")
    (content_dir / "b.md").write_text("---\ntitle: B\ndraft: true\n---\nsecret")
    output_dir = tmp_path / "_build"

    pages = build_site(str(content_dir), str(tmp_path / "templates"), str(output_dir), None, "S",
                        drafts=True)

    assert len(pages) == 2
    assert (output_dir / "b.html").exists()


def test_build_site_draft_excluded_from_feed(tmp_path):
    content_dir = tmp_path / "content"
    content_dir.mkdir()
    (content_dir / "a.md").write_text("---\ntitle: A\ndate: 2026-01-01\n---\npublished")
    (content_dir / "b.md").write_text("---\ntitle: B\ndate: 2026-02-01\ndraft: true\n---\nsecret")
    output_dir = tmp_path / "_build"

    build_site(str(content_dir), str(tmp_path / "templates"), str(output_dir), None, "S",
               base_url="http://example.com")

    feed_text = (output_dir / "feed.xml").read_text()
    assert "a.html" in feed_text
    assert "b.html" not in feed_text


def test_cli_new_draft_flag_sets_front_matter(tmp_path):
    from ssg.__main__ import build_parser

    site_dir = tmp_path / "site"
    parser = build_parser()
    args = parser.parse_args(["--site", str(site_dir), "new", "Secret Post", "--draft"])
    assert args.func(args) == 0
    text = (site_dir / "content" / "posts" / "secret-post.md").read_text()
    assert "draft: true" in text


def test_cli_build_drafts_flag_includes_drafts(tmp_path):
    from ssg.__main__ import build_parser

    site_dir = tmp_path / "site"
    parser = build_parser()
    new_args = parser.parse_args(["--site", str(site_dir), "new", "Secret Post", "--draft"])
    new_args.func(new_args)

    args = parser.parse_args(["--site", str(site_dir), "build"])
    args.func(args)
    assert not (site_dir / "_build" / "secret-post.html").exists()

    drafts_args = parser.parse_args(["--site", str(site_dir), "--drafts", "build"])
    drafts_args.func(drafts_args)
    assert (site_dir / "_build" / "secret-post.html").exists()


def test_parse_tags_splits_and_strips():
    assert parse_tags({"tags": "python, tutorial,  fun "}) == ["python", "tutorial", "fun"]


def test_parse_tags_empty():
    assert parse_tags({}) == []
    assert parse_tags({"tags": ""}) == []


def test_slugify_tag():
    assert slugify_tag("Static Sites") == "static-sites"
    assert slugify_tag("") == "tag"


def test_group_by_tag_first_seen_order():
    pages = [
        {"title": "A", "tags": "python, web"},
        {"title": "B", "tags": "web"},
        {"title": "C", "tags": ""},
    ]
    groups = group_by_tag(pages)
    assert list(groups.keys()) == ["python", "web"]
    assert [p["title"] for p in groups["python"]] == ["A"]
    assert [p["title"] for p in groups["web"]] == ["A", "B"]


def test_build_site_writes_tag_pages(tmp_path):
    content_dir = tmp_path / "content"
    content_dir.mkdir()
    (content_dir / "a.md").write_text("---\ntitle: A\ndate: 2026-01-01\ntags: python, web\n---\nBody A.\n")
    (content_dir / "b.md").write_text("---\ntitle: B\ndate: 2026-01-02\ntags: web\n---\nBody B.\n")
    (content_dir / "c.md").write_text("---\ntitle: C\ndate: 2026-01-03\n---\nBody C, no tags.\n")
    output_dir = tmp_path / "_build"

    build_site(str(content_dir), str(tmp_path / "templates"), str(output_dir), None, "Test Site")

    assert (output_dir / "tags" / "python.html").exists()
    assert (output_dir / "tags" / "web.html").exists()
    web_html = (output_dir / "tags" / "web.html").read_text()
    assert ">A</a>" in web_html and ">B</a>" in web_html and ">C</a>" not in web_html
    python_html = (output_dir / "tags" / "python.html").read_text()
    assert ">A</a>" in python_html and ">B</a>" not in python_html

    index_html = (output_dir / "tags" / "index.html").read_text()
    assert "python.html" in index_html
    assert "web.html" in index_html

    a_html = (output_dir / "a.html").read_text()
    assert "tags/python.html" in a_html
    assert "tags/web.html" in a_html


def test_paginate_no_page_size_returns_one_chunk():
    assert paginate([1, 2, 3], None) == [[1, 2, 3]]
    assert paginate([1, 2, 3], 0) == [[1, 2, 3]]


def test_paginate_exact_multiple():
    assert paginate([1, 2, 3, 4], 2) == [[1, 2], [3, 4]]


def test_paginate_with_remainder():
    assert paginate([1, 2, 3, 4, 5], 2) == [[1, 2], [3, 4], [5]]


def test_paged_filename():
    assert paged_filename("index.html", 1) == "index.html"
    assert paged_filename("index.html", 2) == "index2.html"
    assert paged_filename("python.html", 3) == "python3.html"


def test_pagination_links_single_page_is_empty():
    assert pagination_links(1, 1, lambda n: f"page{n}.html") == ""


def test_pagination_links_first_page_has_only_next():
    html = pagination_links(1, 3, lambda n: f"page{n}.html")
    assert "page2.html" in html
    assert "newer" not in html
    assert "older" in html


def test_pagination_links_last_page_has_only_prev():
    html = pagination_links(3, 3, lambda n: f"page{n}.html")
    assert "page2.html" in html
    assert "older" not in html
    assert "newer" in html


def test_pagination_links_middle_page_has_both():
    html = pagination_links(2, 3, lambda n: f"page{n}.html")
    assert "page1.html" in html
    assert "page3.html" in html


def test_build_site_paginates_index(tmp_path):
    content_dir = tmp_path / "content"
    content_dir.mkdir()
    for i in range(5):
        (content_dir / f"p{i}.md").write_text(
            f"---\ntitle: Post {i}\ndate: 2026-01-0{i + 1}\n---\nBody {i}.\n"
        )
    output_dir = tmp_path / "_build"

    build_site(str(content_dir), str(tmp_path / "templates"), str(output_dir), None,
               "Test Site", page_size=2)

    assert (output_dir / "index.html").exists()
    assert (output_dir / "index2.html").exists()
    assert (output_dir / "index3.html").exists()
    assert not (output_dir / "index4.html").exists()

    page1 = (output_dir / "index.html").read_text()
    assert "Post 4" in page1 and "Post 3" in page1  # newest-first, page 1
    assert "Post 2" not in page1
    assert "index2.html" in page1
    assert "newer" not in page1

    page3 = (output_dir / "index3.html").read_text()
    assert "Post 0" in page3
    assert "index2.html" in page3
    assert "older" not in page3


def test_build_site_no_page_size_single_index(tmp_path):
    content_dir = tmp_path / "content"
    content_dir.mkdir()
    for i in range(5):
        (content_dir / f"p{i}.md").write_text(f"---\ntitle: Post {i}\n---\nBody {i}.\n")
    output_dir = tmp_path / "_build"

    build_site(str(content_dir), str(tmp_path / "templates"), str(output_dir), None, "Test Site")

    assert (output_dir / "index.html").exists()
    assert not (output_dir / "index2.html").exists()


def test_build_site_paginates_tag_pages(tmp_path):
    content_dir = tmp_path / "content"
    content_dir.mkdir()
    for i in range(3):
        (content_dir / f"p{i}.md").write_text(
            f"---\ntitle: Post {i}\ndate: 2026-01-0{i + 1}\ntags: python\n---\nBody {i}.\n"
        )
    output_dir = tmp_path / "_build"

    build_site(str(content_dir), str(tmp_path / "templates"), str(output_dir), None,
               "Test Site", page_size=2)

    assert (output_dir / "tags" / "python.html").exists()
    assert (output_dir / "tags" / "python2.html").exists()
    page1 = (output_dir / "tags" / "python.html").read_text()
    assert "python2.html" in page1


def test_cli_page_size_flag(tmp_path):
    from ssg.__main__ import build_parser

    site_dir = tmp_path / "site"
    content_dir = site_dir / "content"
    content_dir.mkdir(parents=True)
    for i in range(3):
        (content_dir / f"p{i}.md").write_text(f"---\ntitle: Post {i}\n---\nBody {i}.\n")
    parser = build_parser()
    args = parser.parse_args(["--site", str(site_dir), "--page-size", "2", "build"])
    assert args.func(args) == 0
    assert (site_dir / "_build" / "index.html").exists()
    assert (site_dir / "_build" / "index2.html").exists()


def test_cli_page_size_from_config(tmp_path):
    from ssg.__main__ import build_parser

    site_dir = tmp_path / "site"
    content_dir = site_dir / "content"
    content_dir.mkdir(parents=True)
    for i in range(3):
        (content_dir / f"p{i}.md").write_text(f"---\ntitle: Post {i}\n---\nBody {i}.\n")
    (site_dir / "ssg.toml").write_text("[site]\npage_size = 2\n")
    parser = build_parser()
    args = parser.parse_args(["--site", str(site_dir), "build"])
    assert args.func(args) == 0
    assert args.page_size == 2
    assert (site_dir / "_build" / "index2.html").exists()


def test_build_site_no_tags_no_tag_pages(tmp_path):
    content_dir = tmp_path / "content"
    content_dir.mkdir()
    (content_dir / "a.md").write_text("---\ntitle: A\n---\nBody, no tags anywhere.\n")
    output_dir = tmp_path / "_build"

    build_site(str(content_dir), str(tmp_path / "templates"), str(output_dir), None, "Test Site")

    assert not (output_dir / "tags").exists()


def test_default_page_template_links_back_to_index(tmp_path):
    content_dir = tmp_path / "content"
    content_dir.mkdir()
    (content_dir / "a.md").write_text("---\ntitle: A\ntags: python\n---\nBody A.\n")
    output_dir = tmp_path / "_build"

    build_site(str(content_dir), str(tmp_path / "templates"), str(output_dir), None, "Test Site")

    a_html = (output_dir / "a.html").read_text()
    assert 'href="index.html"' in a_html


def test_default_tag_templates_link_back_to_index(tmp_path):
    content_dir = tmp_path / "content"
    content_dir.mkdir()
    (content_dir / "a.md").write_text("---\ntitle: A\ntags: python\n---\nBody A.\n")
    output_dir = tmp_path / "_build"

    build_site(str(content_dir), str(tmp_path / "templates"), str(output_dir), None, "Test Site")

    tag_html = (output_dir / "tags" / "python.html").read_text()
    assert 'href="../index.html"' in tag_html
    tag_index_html = (output_dir / "tags" / "index.html").read_text()
    assert 'href="../index.html"' in tag_index_html


def test_build_site_excludes_draft_from_tag_pages(tmp_path):
    content_dir = tmp_path / "content"
    content_dir.mkdir()
    (content_dir / "a.md").write_text("---\ntitle: A\ntags: python\ndraft: true\n---\nSecret.\n")
    (content_dir / "b.md").write_text("---\ntitle: B\ntags: python\n---\nPublic.\n")
    output_dir = tmp_path / "_build"

    build_site(str(content_dir), str(tmp_path / "templates"), str(output_dir), None, "Test Site")

    python_html = (output_dir / "tags" / "python.html").read_text()
    assert ">A</a>" not in python_html
    assert ">B</a>" in python_html


def test_scan_signature_detects_added_file(tmp_path):
    content_dir = tmp_path / "content"
    content_dir.mkdir()
    (content_dir / "a.md").write_text("---\ntitle: A\n---\nBody.\n")

    before = scan_signature([str(content_dir)])
    (content_dir / "b.md").write_text("---\ntitle: B\n---\nBody.\n")
    after = scan_signature([str(content_dir)])

    assert before != after
    assert len(after) == len(before) + 1


def test_scan_signature_skips_missing_dirs(tmp_path):
    missing = str(tmp_path / "does-not-exist")
    assert scan_signature([missing, None]) == {}


def test_watch_loop_builds_once_immediately(tmp_path):
    content_dir = tmp_path / "content"
    content_dir.mkdir()
    (content_dir / "a.md").write_text("---\ntitle: A\n---\nBody.\n")
    output_dir = tmp_path / "_build"

    stop_event = threading.Event()
    stop_event.set()  # stop before the poll loop ever sleeps
    builds = []

    watch_loop(str(content_dir), str(tmp_path / "templates"), str(output_dir), None, "Test",
               stop_event=stop_event, sleep_fn=lambda s: None, on_build=builds.append)

    assert len(builds) == 1
    assert (output_dir / "a.html").exists()


def test_watch_loop_rebuilds_on_change(tmp_path):
    content_dir = tmp_path / "content"
    content_dir.mkdir()
    page_path = content_dir / "a.md"
    page_path.write_text("---\ntitle: A\n---\nOriginal body.\n")
    output_dir = tmp_path / "_build"

    stop_event = threading.Event()
    builds = []
    calls = {"n": 0}

    def fake_sleep(_interval):
        calls["n"] += 1
        if calls["n"] == 1:
            # ensure a distinct mtime even on filesystems with coarse resolution
            new_mtime = os.path.getmtime(page_path) + 5
            page_path.write_text("---\ntitle: A\n---\nUpdated body.\n")
            os.utime(page_path, (new_mtime, new_mtime))
        else:
            stop_event.set()

    watch_loop(str(content_dir), str(tmp_path / "templates"), str(output_dir), None, "Test",
               stop_event=stop_event, sleep_fn=fake_sleep, on_build=builds.append)

    assert len(builds) == 2
    assert "Updated body" in (output_dir / "a.html").read_text()


def test_watch_loop_no_rebuild_without_changes(tmp_path):
    content_dir = tmp_path / "content"
    content_dir.mkdir()
    (content_dir / "a.md").write_text("---\ntitle: A\n---\nBody.\n")
    output_dir = tmp_path / "_build"

    stop_event = threading.Event()
    builds = []
    calls = {"n": 0}

    def fake_sleep(_interval):
        calls["n"] += 1
        if calls["n"] >= 3:
            stop_event.set()

    watch_loop(str(content_dir), str(tmp_path / "templates"), str(output_dir), None, "Test",
               stop_event=stop_event, sleep_fn=fake_sleep, on_build=builds.append)

    assert len(builds) == 1


def test_load_config_absent(tmp_path):
    assert load_config(str(tmp_path)) == {}


def test_load_config_basic(tmp_path):
    (tmp_path / "ssg.toml").write_text(
        '[site]\ntitle = "Config Title"\nbase_url = "https://example.com"\ndrafts = true\n'
    )
    config = load_config(str(tmp_path))
    assert config == {
        "site": {"title": "Config Title", "base_url": "https://example.com", "drafts": True}
    }


def test_load_config_malformed(tmp_path):
    (tmp_path / "ssg.toml").write_text("this is not [ valid toml")
    with pytest.raises(ConfigError):
        load_config(str(tmp_path))


def _make_site(tmp_path):
    site_dir = tmp_path / "site"
    content_dir = site_dir / "content"
    content_dir.mkdir(parents=True)
    (content_dir / "a.md").write_text("---\ntitle: A\n---\nBody.\n")
    return site_dir


def test_cli_build_uses_config_when_no_flags(tmp_path):
    from ssg.__main__ import build_parser

    site_dir = _make_site(tmp_path)
    (site_dir / "ssg.toml").write_text(
        '[site]\ntitle = "From Config"\nbase_url = "https://example.com"\n'
    )
    parser = build_parser()
    args = parser.parse_args(["--site", str(site_dir), "build"])
    assert args.func(args) == 0
    assert args.title == "From Config"
    assert args.base_url == "https://example.com"
    index_html = (site_dir / "_build" / "index.html").read_text()
    assert "From Config" in index_html
    assert (site_dir / "_build" / "feed.xml").exists()


def test_cli_flags_override_config(tmp_path):
    from ssg.__main__ import build_parser

    site_dir = _make_site(tmp_path)
    (site_dir / "ssg.toml").write_text('[site]\ntitle = "From Config"\n')
    parser = build_parser()
    args = parser.parse_args(["--site", str(site_dir), "--title", "From CLI", "build"])
    assert args.func(args) == 0
    assert args.title == "From CLI"
    index_html = (site_dir / "_build" / "index.html").read_text()
    assert "From CLI" in index_html


def test_cli_build_no_config_file_unchanged(tmp_path):
    from ssg.__main__ import build_parser

    site_dir = _make_site(tmp_path)
    parser = build_parser()
    args = parser.parse_args(["--site", str(site_dir), "build"])
    assert args.func(args) == 0
    assert args.title == "My Site"
    assert args.base_url is None
    assert args.drafts is False


def test_cli_build_malformed_config_clean_error(tmp_path, capsys):
    from ssg.__main__ import build_parser

    site_dir = _make_site(tmp_path)
    (site_dir / "ssg.toml").write_text("not [ valid")
    parser = build_parser()
    args = parser.parse_args(["--site", str(site_dir), "build"])
    assert args.func(args) == 1
    err = capsys.readouterr().err
    assert "error:" in err


def test_highlight_unrecognized_language_returns_none():
    assert highlight_code("x = 1", "cobol") is None


def test_highlight_python_keyword_and_string_and_comment():
    out = highlight_code('def f(x):\n    return "hi"  # done\n', "python")
    assert '<span class="tok-keyword">def</span>' in out
    assert '<span class="tok-keyword">return</span>' in out
    assert '<span class="tok-string">&quot;hi&quot;</span>' in out
    assert '<span class="tok-comment"># done</span>' in out


def test_highlight_python_number():
    out = highlight_code("x = 42", "python")
    assert '<span class="tok-number">42</span>' in out


def test_highlight_escapes_html_in_code():
    out = highlight_code('s = "<script>"', "python")
    assert "<script>" not in out
    assert "&lt;script&gt;" in out


def test_highlight_javascript_keyword():
    out = highlight_code("const x = 1; // note", "javascript")
    assert '<span class="tok-keyword">const</span>' in out
    assert '<span class="tok-comment">// note</span>' in out


def test_highlight_bash_keyword_and_variable():
    out = highlight_code("if [ -f $FILE ]; then echo hi; fi", "bash")
    assert '<span class="tok-keyword">if</span>' in out
    assert '<span class="tok-variable">$FILE</span>' in out


def test_highlight_json_literal():
    out = highlight_code('{"ok": true, "n": 1}', "json")
    assert '<span class="tok-keyword">true</span>' in out
    assert '<span class="tok-string">&quot;ok&quot;</span>' in out
    assert '<span class="tok-number">1</span>' in out


def test_highlight_language_aliases():
    assert highlight_code("x = 1", "py") == highlight_code("x = 1", "python")
    assert highlight_code("let x = 1", "js") == highlight_code("let x = 1", "javascript")
    assert highlight_code("echo hi", "sh") == highlight_code("echo hi", "shell")


def test_supported_languages_lists_aliases_and_canonical():
    langs = supported_languages()
    assert "python" in langs
    assert "py" in langs
    assert "json" in langs


def test_markdown_fenced_code_with_language_gets_highlighted():
    html = render_markdown("```python\ndef f():\n    pass\n```")
    assert '<code class="language-python">' in html
    assert '<span class="tok-keyword">def</span>' in html


def test_markdown_fenced_code_unknown_language_falls_back_to_plain():
    html = render_markdown("```cobol\nDISPLAY 'HI'.\n```")
    assert "<pre><code>" in html
    assert "tok-" not in html
    assert "DISPLAY" in html


def test_markdown_fenced_code_no_language_unchanged():
    html = render_markdown("```\nplain text\n```")
    assert "<pre><code>plain text</code></pre>" in html


def test_image_renders_as_img_tag_not_link():
    from ssg.markdown import render

    out = render("See ![a diagram](img/pi.png) here.")
    assert '<img src="img/pi.png" alt="a diagram">' in out
    assert "<a " not in out
    assert "!" not in out.replace("<img", "")


def test_image_inside_link_and_empty_alt():
    from ssg.markdown import render

    out = render("![](x.png) and [text](http://e.com)")
    assert '<img src="x.png" alt="">' in out
    assert '<a href="http://e.com">text</a>' in out


def _build_with_tags(tmp_path, static_dir=None):
    content_dir = tmp_path / "content"
    content_dir.mkdir()
    (content_dir / "a.md").write_text("---\ntitle: A\ntags: x\n---\nbody")
    output_dir = tmp_path / "_build"
    build_site(str(content_dir), str(tmp_path / "templates"), str(output_dir), static_dir, "S")
    return output_dir


def test_default_templates_have_theme_toggle(tmp_path):
    out = _build_with_tags(tmp_path)
    for name in ["a.html", "index.html", "404.html", "tags/x.html", "tags/index.html"]:
        html = (out / name).read_text()
        assert html.count('class="theme-toggle"') == 1, name
        assert html.count("<script>") == 1, name
        assert 'localStorage.getItem("theme")' in html, name
        assert "<header>" in html and html.index("<header>") < html.index("theme-toggle"), name
        assert "src=" not in html.split("</head>")[0], name  # inline only, no external script


def test_default_css_has_dark_palette_and_system_preference(tmp_path):
    css = (_build_with_tags(tmp_path) / "static" / "style.css").read_text()
    assert "@media (prefers-color-scheme: dark)" in css
    assert ':root:not([data-theme="light"])' in css
    assert ':root[data-theme="dark"]' in css
    assert "var(--bg)" in css and "var(--fg)" in css
    # toggle is hidden unless JS ran, so no-JS pages show no dead button
    assert ".theme-toggle {\n  display: none;" in css
    assert ".js .theme-toggle" in css


def test_site_static_style_css_replaces_default_theme(tmp_path):
    static_dir = tmp_path / "static"
    static_dir.mkdir()
    (static_dir / "style.css").write_text("body { color: red; }")
    out = _build_with_tags(tmp_path, str(static_dir))
    assert (out / "static" / "style.css").read_text() == "body { color: red; }"


def test_ordered_list_flat_and_nested():
    out = render_markdown("1. a\n2) b\n   - x\n   - y\n3. c")
    assert out == (
        "<ol>\n<li>a</li>\n<li>b<ul>\n<li>x</li>\n<li>y</li>\n</ul></li>\n"
        "<li>c</li>\n</ol>"
    )


def test_list_kind_change_starts_new_list():
    out = render_markdown("- a\n1. b")
    assert out == "<ul>\n<li>a</li>\n</ul>\n<ol>\n<li>b</li>\n</ol>"


def test_horizontal_rule_between_paragraphs():
    out = render_markdown("one\n\n---\n\ntwo\n\n***\n\n___")
    assert out == "<p>one</p>\n<hr>\n<p>two</p>\n<hr>\n<hr>"


def test_rule_under_paragraph_stays_text_and_code_untouched():
    assert render_markdown("para\n---") == "<p>para ---</p>"
    out = render_markdown("```\n---\n1. x\n```")
    assert "<hr>" not in out and "<ol>" not in out
