"""sitemap.xml reader: the site's own list of its main pages.

Each weekly crawl puts these URLs at the front of the BFS queue, so the main
pages (and new ones such as a campaign that started this week) are read every
week, even when nothing the crawler has visited links to them yet.

The sitemap only sets crawl priority: a URL that is missing here is still
reached through links, and a failure to read the sitemap never stops a crawl.
"""

from __future__ import annotations

import asyncio
import time

# Size-capped input; expat expands no external entities.
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterable

import httpx
from aws_lambda_powertools import Logger

logger = Logger()

#: Sitemaps.org protocol limit for one file (uncompressed).
_MAX_SITEMAP_BYTES: int = 50 * 1024 * 1024
#: Child sitemaps followed from a sitemap index, per crawl.
_MAX_CHILD_SITEMAPS: int = 20
#: URLs taken from all sitemaps together, per crawl.
_MAX_URLS: int = 5_000
#: Polite pause between two sitemap fetches (seconds).
_DELAY_SECONDS: float = 1.0


def parse_sitemap(xml: bytes) -> tuple[list[str], list[str]]:
    """Return ``(page_urls, child_sitemap_urls)`` from a sitemap or sitemap index.

    Tags are matched by local name, so the namespace (or its absence) does not
    matter. Only the ``loc`` directly under ``url`` / ``sitemap`` counts, so
    the image and video ``loc`` of sitemap extensions are not taken as pages.
    Raises ``ET.ParseError`` on malformed XML.
    """
    root = ET.fromstring(xml)
    kind = _local(root.tag)
    entry = {"urlset": "url", "sitemapindex": "sitemap"}.get(kind)
    if entry is None:
        return [], []
    locs: list[str] = []
    for item in root:
        if _local(item.tag) != entry:
            continue
        for el in item:
            if _local(el.tag) == "loc" and el.text and el.text.strip():
                locs.append(el.text.strip())
    return (locs, []) if kind == "urlset" else ([], locs)


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


async def fetch_sitemap_urls(
    client: httpx.AsyncClient,
    sitemap_urls: Iterable[str],
    allowed_hosts: set[str],
    deadline: float,
    is_allowed: Callable[[str], bool] = lambda _url: True,
) -> list[str]:
    """Read the given sitemaps (and the child sitemaps they list) and return page URLs.

    Only http(s) URLs on ``allowed_hosts`` are returned, in sitemap order,
    without duplicates. Every failure is logged and skipped. Reading stops at
    ``deadline`` (a :func:`time.monotonic` value), keeping what was read.
    A sitemap (a child listed in an index too) that ``is_allowed`` rejects is
    not read.
    """
    pending = [u for u in sitemap_urls if _on_hosts(u, allowed_hosts) and is_allowed(u)]
    seen_maps: set[str] = set()
    pages: list[str] = []
    seen_pages: set[str] = set()
    children_followed = 0
    while pending and len(pages) < _MAX_URLS:
        sitemap_url = pending.pop(0)
        if sitemap_url in seen_maps:
            continue
        if seen_maps:
            await asyncio.sleep(_DELAY_SECONDS)
        if time.monotonic() >= deadline:
            logger.warning("sitemap time budget used up", extra={"url": sitemap_url})
            break
        seen_maps.add(sitemap_url)
        xml = await _get(client, sitemap_url, deadline)
        if xml is None:
            continue
        try:
            page_urls, child_urls = parse_sitemap(xml)
        except ET.ParseError:
            logger.warning("sitemap is not valid XML, skipped", extra={"url": sitemap_url})
            continue
        for child in child_urls:
            if children_followed >= _MAX_CHILD_SITEMAPS:
                logger.warning("child sitemap cap reached", extra={"url": sitemap_url})
                break
            if _on_hosts(child, allowed_hosts) and is_allowed(child) and child not in seen_maps:
                pending.append(child)
                children_followed += 1
        for page in page_urls:
            if _on_hosts(page, allowed_hosts) and page not in seen_pages:
                seen_pages.add(page)
                pages.append(page)
                if len(pages) >= _MAX_URLS:
                    break
    logger.info("sitemap read", extra={"sitemaps": len(seen_maps), "urls": len(pages)})
    return pages


async def _get(client: httpx.AsyncClient, url: str, deadline: float) -> bytes | None:
    try:
        async with client.stream("GET", url) as response:
            if response.status_code != 200:
                logger.info("no sitemap at url", extra={"url": url, "status": response.status_code})
                return None
            body = bytearray()
            async for part in response.aiter_bytes():
                body.extend(part)
                if len(body) > _MAX_SITEMAP_BYTES:
                    logger.warning("sitemap too large, skipped", extra={"url": url})
                    return None
                if time.monotonic() >= deadline:
                    logger.warning("sitemap time budget used up mid-read", extra={"url": url})
                    return None
            return bytes(body)
    except httpx.HTTPError as exc:
        logger.warning("sitemap fetch failed", extra={"url": url, "error": str(exc)})
        return None


def _on_hosts(url: str, hosts: set[str]) -> bool:
    try:
        parsed = httpx.URL(url)
    except (httpx.InvalidURL, TypeError):
        return False
    return parsed.scheme in ("http", "https") and parsed.host in hosts
