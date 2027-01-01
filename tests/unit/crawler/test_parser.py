"""Unit tests for :mod:`src.crawler.parser`."""

from __future__ import annotations

import hashlib

import pytest
from hypothesis import given
from hypothesis import strategies as st

from src.common.errors import ParseError
from src.crawler.parser import ContentChunk, ContentParser

SAMPLE_HTML = """
<html><head><title>FAQ</title><style>.x{}</style></head>
<body>
  <nav>menu</nav>
  <h1>口座開設について</h1>
  <p>口座開設はオンラインで完結します。</p>
  <script>console.log('x')</script>
  <footer>copyright</footer>
</body></html>
"""


def test_parse_produces_chunks() -> None:
    parser = ContentParser()
    chunks = parser.parse(SAMPLE_HTML, "https://www.jibunbank.co.jp/faq/")
    assert chunks
    assert all(isinstance(c, ContentChunk) for c in chunks)
    text = chunks[0].text
    # Body content present; nav/script/style/footer stripped.
    assert "口座開設はオンラインで完結します" in text
    assert "console.log" not in text
    assert "menu" not in text
    assert "copyright" not in text


def test_chunk_ids_and_hashes() -> None:
    parser = ContentParser()
    chunks = parser.parse(SAMPLE_HTML, "https://www.jibunbank.co.jp/faq/")
    assert chunks[0].index == 0
    assert chunks[0].chunk_id.endswith("#0")
    assert chunks[0].content_hash == parser.compute_hash(chunks[0].text)


def test_parse_extracts_page_title() -> None:
    parser = ContentParser()
    chunks = parser.parse(SAMPLE_HTML, "https://www.jibunbank.co.jp/faq/")
    assert all(c.title == "FAQ" for c in chunks)


def test_parse_decodes_shift_jis_bytes() -> None:
    """Legacy Shift_JIS pages (meta charset, no HTTP header) must decode cleanly
    when raw bytes are passed — the mojibake fix."""
    html = (
        '<html><head><meta charset="shift_jis"><title>携帯電話番号の再設定</title>'
        "</head><body><p>暗証番号と携帯電話番号の再設定をご希望の場合</p></body></html>"
    )
    raw = html.encode("shift_jis")
    chunks = ContentParser().parse(raw, "https://www.jibunbank.co.jp/pc/business/x.html")
    assert "携帯電話番号の再設定をご希望の場合" in chunks[0].text
    assert "�" not in chunks[0].text  # no replacement char
    assert chunks[0].title == "携帯電話番号の再設定"


def test_compute_hash_matches_sha256() -> None:
    parser = ContentParser()
    text = "テスト本文"
    assert parser.compute_hash(text) == hashlib.sha256(text.encode("utf-8")).hexdigest()


def test_empty_html_raises_parse_error() -> None:
    parser = ContentParser()
    with pytest.raises(ParseError):
        parser.parse("<html><body>   </body></html>", "https://x/")


def test_long_text_chunked_with_overlap() -> None:
    parser = ContentParser(max_chars=100, overlap_chars=20)
    long = "あ" * 500
    pieces = parser._chunk(long, 100)
    assert len(pieces) > 1
    assert all(len(p) <= 100 for p in pieces)
    # Consecutive chunks overlap (end of one == start of next for 20 chars).
    assert pieces[0][-20:] == pieces[1][:20]


@given(st.text(min_size=1, max_size=2000))
def test_compute_hash_deterministic(text: str) -> None:
    parser = ContentParser()
    assert parser.compute_hash(text) == parser.compute_hash(text)
    assert len(parser.compute_hash(text)) == 64


LINK_HTML = """
<html><body>
  <a href="/products/">製品</a>
  <a href="https://www.jibunbank.co.jp/faq/">FAQ</a>
  <a href="https://external.example.com/other">外部</a>
  <a href="https://www.jibunbank.co.jp/page#section">アンカー付き</a>
  <a href="mailto:info@example.com">メール</a>
</body></html>
"""

BASE = "https://www.jibunbank.co.jp/"


def test_extract_links_returns_absolute_same_host() -> None:
    parser = ContentParser()
    links = parser.extract_links(LINK_HTML, BASE)
    assert "https://www.jibunbank.co.jp/products/" in links
    assert "https://www.jibunbank.co.jp/faq/" in links


def test_extract_links_includes_external() -> None:
    # extract_links returns all HTTP/HTTPS links; host filtering is the caller's job.
    parser = ContentParser()
    links = parser.extract_links(LINK_HTML, BASE)
    assert any("external.example.com" in link for link in links)


def test_extract_links_strips_fragment() -> None:
    parser = ContentParser()
    links = parser.extract_links(LINK_HTML, BASE)
    assert all("#" not in link for link in links)


def test_extract_links_excludes_mailto() -> None:
    parser = ContentParser()
    links = parser.extract_links(LINK_HTML, BASE)
    assert not any("mailto" in link for link in links)


def test_extract_links_empty_on_bad_html() -> None:
    parser = ContentParser()
    # Should not raise even on garbage input.
    links = parser.extract_links("", BASE)
    assert isinstance(links, list)


_STUB = (
    "<html><head><title>au PAY 連携優遇プログラム | auじぶん銀行</title>"
    '<meta http-equiv="refresh" content="0; url=/landing/kinri_up_tokuten/">'
    "</head><body><script>ga()</script></body></html>"
)


def test_refresh_target_resolves_a_relative_url() -> None:
    target = ContentParser().refresh_target(_STUB, "https://www.jibunbank.co.jp/program/ginpay/")
    assert target == "https://www.jibunbank.co.jp/landing/kinri_up_tokuten/"


@pytest.mark.parametrize(
    "meta",
    [
        '<meta http-equiv="Refresh" content="0;URL=\'https://x/a/#top\'">',
        '<meta HTTP-EQUIV="refresh" content="1; url = https://x/a/">',
        '<meta http-equiv="refresh" content="0,url=https://x/a/">',
    ],
)
def test_refresh_target_variants(meta: str) -> None:
    assert ContentParser().refresh_target(f"<html><head>{meta}</head></html>", "https://x/") == (
        "https://x/a/"
    )


@pytest.mark.parametrize(
    "html",
    [
        "<html><head><title>t</title></head><body>本文</body></html>",
        '<html><head><meta http-equiv="refresh" content="300"></head></html>',  # reload only
        # A timed refresh is a notice, not a redirect.
        '<html><head><meta http-equiv="refresh" content="300; url=/later/"></head></html>',
        # A short notice before a redirect is page content, not a stub.
        '<html><head><meta http-equiv="refresh" content="3; url=/next/"></head>'
        "<body>手続きが完了しました。3秒後に移動します。</body></html>",
        '<html><head><meta http-equiv="refresh" content="0; noturl=/x/"></head></html>',
        # A page with content stays a page even if it refreshes.
        '<html><head><meta http-equiv="refresh" content="0; url=/x/"></head><body>'
        + "本文" * 200
        + "</body></html>",
        '<html><head><meta http-equiv="refresh" content="0; url=javascript:x()"></head></html>',
    ],
)
def test_refresh_target_none_for_ordinary_pages(html: str) -> None:
    assert ContentParser().refresh_target(html, "https://x/") is None


def test_refresh_target_keeps_spaces_inside_a_quoted_url() -> None:
    html = (
        '<html><head><meta http-equiv="refresh" content="0; URL=\'next page.html\'"></head></html>'
    )
    assert ContentParser().refresh_target(html, "https://x/d/") == "https://x/d/next page.html"


def test_link_texts_reads_the_text_or_the_image_alt() -> None:
    from src.crawler.parser import ContentParser

    html = (
        '<a href="/faq_detail.html?id=1#top"><span>こちら</span></a>'
        '<a href="b.html"><img src="i.png" alt="バナー"></a>'
        '<a href="mailto:x@example.com">mail</a>'
    )
    assert ContentParser().link_texts(html, "https://help.jibunbank.co.jp/") == [
        ("https://help.jibunbank.co.jp/faq_detail.html?id=1", "こちら"),
        ("https://help.jibunbank.co.jp/b.html", "バナー"),
    ]


def test_every_chunk_of_a_page_carries_its_version_and_count() -> None:
    from src.crawler.parser import page_version

    parser = ContentParser(max_chars=100, overlap_chars=20)
    html = "<html><body><p>" + "あ" * 250 + "</p></body></html>"
    chunks = parser.parse(html, "https://x/campaign/")
    assert len(chunks) > 1
    assert {c.page_chunks for c in chunks} == {len(chunks)}
    assert {c.page_version for c in chunks} == {
        page_version([c.content_hash for c in chunks])
    }
    # Any change to the page gives every chunk a new version.
    changed = parser.parse(html.replace("あ", "い", 1), "https://x/campaign/")
    assert changed[-1].text == chunks[-1].text
    assert changed[-1].page_version != chunks[-1].page_version
