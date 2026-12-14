"""Unit tests for :mod:`src.crawler.sitemap`."""

from __future__ import annotations

import time
import xml.etree.ElementTree as ET

import httpx
import pytest

from src.crawler import sitemap
from src.crawler.sitemap import fetch_sitemap_urls, parse_sitemap

WWW = "www.jibunbank.co.jp"
NS = 'xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"'


@pytest.fixture(autouse=True)
def _no_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sitemap, "_DELAY_SECONDS", 0.0)


def _later() -> float:
    return time.monotonic() + 60


def _urlset(*urls: str, ns: str = NS) -> bytes:
    body = "".join(f"<url><loc> {u} </loc></url>" for u in urls)
    return f'<?xml version="1.0" encoding="UTF-8"?><urlset {ns}>{body}</urlset>'.encode()


def _index(*maps: str) -> bytes:
    body = "".join(f"<sitemap><loc>{m}</loc></sitemap>" for m in maps)
    return f"<sitemapindex {NS}>{body}</sitemapindex>".encode()


def _client(routes: dict[str, httpx.Response]) -> httpx.AsyncClient:
    def handle(request: httpx.Request) -> httpx.Response:
        return routes.get(str(request.url), httpx.Response(404))

    return httpx.AsyncClient(transport=httpx.MockTransport(handle))


def test_parse_urlset_with_and_without_namespace() -> None:
    assert parse_sitemap(_urlset("https://a/1", "https://a/2")) == (
        ["https://a/1", "https://a/2"],
        [],
    )
    assert parse_sitemap(_urlset("https://a/1", ns="")) == (["https://a/1"], [])


def test_parse_sitemap_index_returns_children() -> None:
    assert parse_sitemap(_index("https://a/s1.xml")) == ([], ["https://a/s1.xml"])


def test_parse_unknown_root_returns_nothing_and_malformed_raises() -> None:
    assert parse_sitemap(b"<html><loc>https://a/</loc></html>") == ([], [])
    with pytest.raises(ET.ParseError):
        parse_sitemap(b"<urlset><url>")


async def test_fetch_keeps_only_allowed_hosts_in_order_without_duplicates() -> None:
    root = f"https://{WWW}/sitemap.xml"
    xml = _urlset(
        f"https://{WWW}/b/",
        "https://evil.example/x/",
        f"http://{WWW}/a/",
        f"https://{WWW}/b/",
        "ftp://www.jibunbank.co.jp/f",
    )
    async with _client({root: httpx.Response(200, content=xml)}) as client:
        urls = await fetch_sitemap_urls(client, [root], {WWW}, _later())
    assert urls == [f"https://{WWW}/b/", f"http://{WWW}/a/"]


async def test_fetch_follows_an_index_on_allowed_hosts_only() -> None:
    root = f"https://{WWW}/sitemap.xml"
    child = f"https://{WWW}/s1.xml"
    routes = {
        root: httpx.Response(200, content=_index(child, "https://evil.example/s.xml", root)),
        child: httpx.Response(200, content=_urlset(f"https://{WWW}/c/")),
    }
    async with _client(routes) as client:
        assert await fetch_sitemap_urls(client, [root], {WWW}, _later()) == [f"https://{WWW}/c/"]


async def test_fetch_skips_missing_malformed_and_unreachable_sitemaps() -> None:
    bad = f"https://{WWW}/bad.xml"
    missing = f"https://{WWW}/missing.xml"

    def handle(request: httpx.Request) -> httpx.Response:
        if str(request.url) == bad:
            return httpx.Response(200, content=b"<urlset><url>")
        if request.url.host == "help.jibunbank.co.jp":
            raise httpx.ConnectError("down")
        return httpx.Response(404)

    hosts = {WWW, "help.jibunbank.co.jp"}
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        urls = await fetch_sitemap_urls(
            client, [bad, missing, "https://help.jibunbank.co.jp/sitemap.xml"], hosts, _later()
        )
    assert urls == []


async def test_fetch_skips_a_sitemap_over_the_size_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sitemap, "_MAX_SITEMAP_BYTES", 10)
    root = f"https://{WWW}/sitemap.xml"
    async with _client({root: httpx.Response(200, content=_urlset(f"https://{WWW}/a/"))}) as c:
        assert await fetch_sitemap_urls(c, [root], {WWW}, _later()) == []


async def test_fetch_stops_at_the_url_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sitemap, "_MAX_URLS", 2)
    root = f"https://{WWW}/sitemap.xml"
    xml = _urlset(*(f"https://{WWW}/{i}/" for i in range(5)))
    async with _client({root: httpx.Response(200, content=xml)}) as client:
        assert len(await fetch_sitemap_urls(client, [root], {WWW}, _later())) == 2


def test_parse_ignores_image_and_video_locs() -> None:
    xml = (
        f'<urlset {NS} xmlns:image="http://www.google.com/schemas/sitemap-image/1.1">'
        "<url><loc>https://a/p/</loc><image:image><image:loc>https://a/i.jpg</image:loc>"
        "</image:image></url></urlset>"
    ).encode()
    assert parse_sitemap(xml) == (["https://a/p/"], [])


async def test_fetch_reads_nothing_after_the_deadline() -> None:
    root = f"https://{WWW}/sitemap.xml"
    async with _client({root: httpx.Response(200, content=_urlset(f"https://{WWW}/a/"))}) as c:
        assert await fetch_sitemap_urls(c, [root], {WWW}, time.monotonic() - 1) == []


async def test_fetch_skips_sitemaps_the_predicate_rejects_including_index_children() -> None:
    root = f"https://{WWW}/sitemap.xml"
    ok, blocked = f"https://{WWW}/s1.xml", f"https://{WWW}/private/s2.xml"
    routes = {
        root: httpx.Response(200, content=_index(ok, blocked)),
        ok: httpx.Response(200, content=_urlset(f"https://{WWW}/a/")),
        blocked: httpx.Response(200, content=_urlset(f"https://{WWW}/b/")),
    }
    async with _client(routes) as client:
        urls = await fetch_sitemap_urls(
            client, [root], {WWW}, _later(), lambda u: "/private/" not in u
        )
    assert urls == [f"https://{WWW}/a/"]
