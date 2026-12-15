"""CrawlerLambda entry point (US-2.1 weekly crawl, US-2.2 diff update).

Triggered weekly by EventBridge Scheduler. The handler performs a BFS crawl
restricted to the same hosts as the seed URLs in ``CRAWLER_TARGET_URLS``. It:

1. resumes the BFS queue/visited set persisted from the previous invocation
   (or starts a fresh cycle from the seed URLs if none is persisted, or the
   previous cycle finished),
2. loads ``robots.txt`` per host and obeys disallow rules,
3. fetches each URL with ``httpx`` honouring a 1-3s polite random delay,
4. parses + chunks the HTML, persists raw text to S3,
5. extracts same-host links and enqueues them for BFS continuation,
6. stops gracefully 60s before the Lambda deadline and persists the remaining
   queue/visited set for the next invocation,
7. computes a content diff against the ContentDiff table, scoped to the pages
   crawled this invocation,
8. commits the diff and asynchronously invokes the EmbedderLambda with it.

One invocation reads only a few hundred pages, so a full BFS cycle spans many
invocations. The weekly schedule sends ``{"autoContinue": true}``: each
invocation that leaves pages in the queue re-invokes itself, up to
:data:`_MAX_CHAINS` times, so the cycle finishes within the week. (Lambda's
recursive loop detection would stop the chain after ~16 calls; the function
is deployed with it set to Allow, and this cap bounds the chain instead.) When the
queue empties (every reachable page has been visited once this cycle), the
next run starts a new cycle from the seed URLs with an empty visited set, so
previously-crawled pages are re-crawled to detect content changes.

The first invocation of a run (one without ``chainsLeft``) also reads the
sitemap of each host and puts its URLs at the front of the queue, even if
they were already visited this cycle, so the site's main pages and new pages
are read every week. It also finds chunks that ContentDiff records but the
VectorStore lacks (an Embedder run once failed to store them), marks them
in ContentDiff so they count as changed, and reads their pages first, so they
are sent again.
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import time
from collections import deque
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse

import boto3
import httpx
from aws_lambda_powertools import Logger

from src.common.errors import (
    CrawlerError,
    FetchTimeoutError,
    ParseError,
    S3AccessError,
)
from src.crawler.differ import DifferEngine, DiffResult
from src.crawler.parser import ContentChunk, ContentParser
from src.crawler.reconcile import find_unindexed, forget, mark_unindexed
from src.crawler.robots import USER_AGENT, RobotsTxtGuard
from src.crawler.s3_store import S3ContentStore
from src.crawler.sitemap import fetch_sitemap_urls
from src.crawler.state_store import CrawlStateStore

logger = Logger()

_FETCH_TIMEOUT_SECONDS: float = 30.0
_MIN_DELAY_SECONDS: float = 1.0
_MAX_DELAY_SECONDS: float = 3.0
# Stop enqueueing new pages this many ms before the Lambda deadline.
_TIMEOUT_MARGIN_MS: int = 60_000
# Cap on chained self-invocations (~15 min each) in one run, so a chain can
# never loop forever. One invocation reads ~360 pages; a cycle of ~8,500 URLs
# needs ~24. 40 chains ≈ 10h, well within the week between runs.
_MAX_CHAINS: int = 40
# Most time the sitemap step may take before the BFS loop starts.
_SITEMAP_BUDGET_SECONDS: float = 120.0
# FAQ host: distinct articles are addressed via the `id` query parameter, so
# it must be preserved. All other query parameters (tracking/session params)
# are dropped to avoid a crawler-trap explosion of near-duplicate URLs.
_FAQ_HOSTS: frozenset[str] = frozenset({"help.jibunbank.co.jp", "www.help.jibunbank.co.jp"})
# Only these Content-Types are treated as parseable pages. Non-HTML responses
# (e.g. PDFs linked from a page) are skipped: BeautifulSoup.get_text() on a
# PDF's raw bytes returns nearly the entire binary as "text", producing
# thousands of meaningless chunks for a single document.
_HTML_CONTENT_TYPES: tuple[str, ...] = ("text/html", "application/xhtml+xml")


def _target_urls() -> list[str]:
    """Parse the ``CRAWLER_TARGET_URLS`` JSON-list environment variable."""
    raw = os.environ.get("CRAWLER_TARGET_URLS", "[]")
    try:
        urls = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise CrawlerError("CRAWLER_TARGET_URLS is not valid JSON") from exc
    if not isinstance(urls, list):
        raise CrawlerError("CRAWLER_TARGET_URLS must be a JSON list")
    return [str(u) for u in urls]


def _normalize_url(url: str) -> str:
    """Strip fragment; canonicalize scheme to https; normalize the query string.

    The scheme is forced to https so the same page reachable over both http and
    https is not crawled (and embedded) twice — that duplication previously
    doubled the corpus and filled search results with http/https twins.

    On the FAQ host, only the `id` parameter (which selects the article) is
    kept; on all other hosts the query string is dropped entirely. This
    prevents tracking/session query parameters from causing a crawler-trap
    explosion of near-duplicate URLs.
    """
    p = urlparse(url)
    path = p.path if p.path else "/"
    scheme = "https" if p.scheme in ("http", "https") else p.scheme
    if p.hostname in _FAQ_HOSTS:
        kept = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if k == "id"]
        query = urlencode(kept)
    else:
        query = ""
    return p._replace(scheme=scheme, fragment="", path=path, query=query).geturl()


def _initial_state(
    loaded: tuple[deque[str], set[str]] | None, seeds: list[str]
) -> tuple[deque[str], set[str]]:
    """Return the BFS ``(queue, visited)`` to resume from.

    Starts a fresh crawl cycle (seed URLs, empty visited set) when no state
    was persisted yet, or the previous cycle finished (empty queue) —
    restarting the cycle is what allows already-visited pages to be
    re-crawled for diff detection.
    """
    if loaded is None or not loaded[0]:
        return deque(_normalize_url(u) for u in seeds), set()
    return loaded


async def _load_state(
    state_store: CrawlStateStore, seeds: list[str]
) -> tuple[deque[str], set[str]]:
    """Load persisted BFS state, falling back to a fresh cycle on S3 failure.

    A failure to read the persisted state must not abort the whole crawl —
    it degrades to the same "start fresh from seeds" behaviour as if no
    state had ever been persisted.
    """
    try:
        loaded = await state_store.load()
    except S3AccessError:
        logger.exception("failed to load BFS state; starting a fresh crawl cycle")
        loaded = None
    return _initial_state(loaded, seeds)


def _prioritize(
    queue: deque[str], visited: set[str], urls: list[str]
) -> tuple[deque[str], set[str]]:
    """Put ``urls`` (normalized, in order) at the front of the queue.

    They are removed from ``visited`` too, so a page already read earlier in
    this cycle is read again: the sitemap lists the pages that matter most and
    that change (new campaigns appear on them).
    """
    front: list[str] = []
    seen: set[str] = set()
    for url in urls:
        norm = _normalize_url(url)
        if norm not in seen:
            seen.add(norm)
            front.append(norm)
    rest = [u for u in queue if u not in seen]
    return deque(front + rest), visited - seen


async def _load_guard(
    url: str, guards: dict[str, RobotsTxtGuard], errors: list[str]
) -> RobotsTxtGuard | None:
    """Return the robots guard for ``url``'s host, loading it on first use."""
    host = httpx.URL(url).host
    guard = guards.get(host)
    if guard is None:
        guard = RobotsTxtGuard()
        try:
            await guard.load(url)
        except FetchTimeoutError as exc:
            errors.append(f"{url}: robots load failed: {exc.message}")
            return None
        guards[host] = guard
    return guard


async def _sitemap_page_urls(
    client: httpx.AsyncClient,
    seeds: list[str],
    allowed_hosts: set[str],
    guards: dict[str, RobotsTxtGuard],
    errors: list[str],
    budget_s: float = _SITEMAP_BUDGET_SECONDS,
) -> list[str]:
    """Read each host's sitemaps: those robots.txt lists on the host, else ``/sitemap.xml``.

    Sitemaps robots.txt disallows are not read; a host whose robots.txt could
    not be loaded is skipped (the BFS loop skips its pages too).
    """
    deadline = time.monotonic() + budget_s
    sitemaps: list[str] = []
    for host in sorted(allowed_hosts):
        seed = next((s for s in seeds if httpx.URL(s).host == host), f"https://{host}/")
        guard = await _load_guard(seed, guards, errors)
        if guard is None:
            continue
        listed = [u for u in guard.sitemaps() if _host_of(u) == host]
        candidates = listed or [f"https://{host}/sitemap.xml"]
        sitemaps.extend(u for u in candidates if guard.is_allowed(u))

    def robots_allow(url: str) -> bool:
        guard = guards.get(_host_of(url) or "")
        return guard is not None and guard.is_allowed(url)

    return await fetch_sitemap_urls(client, sitemaps, allowed_hosts, deadline, robots_allow)


def _host_of(url: str) -> str | None:
    try:
        return httpx.URL(url).host
    except httpx.InvalidURL:
        return None


async def _unindexed_page_urls(diff_table: Any, allowed_hosts: set[str]) -> list[str]:
    """Mark ContentDiff chunks the VectorStore lacks to be sent again; return their pages.

    A row whose URL a crawl can produce (normalized, on an allowed host) is
    marked, not deleted, so the crawl still sends the delete if the page no
    longer yields that chunk. Any other row is deleted: no crawl can produce
    its chunk id again, and the chunk is not indexed anyway. Never raises: a
    failure only skips this step for this run.
    """
    try:
        vector_table = boto3.resource("dynamodb").Table(os.environ["VECTOR_STORE_TABLE_NAME"])
        missing = await find_unindexed(diff_table, vector_table)
        if not missing:
            return []
        resend = {
            cid: url
            for cid, url in missing.items()
            if _host_of(url) in allowed_hosts and _normalize_url(url) == url
        }
        unreachable = sorted(missing.keys() - resend.keys())
        await mark_unindexed(diff_table, resend)
    except Exception:
        logger.exception("reconcile failed; skipped this run")
        return []
    try:
        await forget(diff_table, unreachable)
    except Exception:
        logger.exception("reconcile: failed to delete unreachable rows; retried next run")
    urls = sorted(set(resend.values()))
    logger.warning(
        "reconcile: unindexed chunks marked to be sent again; their pages are read first",
        extra={"resend_chunks": len(resend), "pages": len(urls), "forgotten": len(unreachable)},
    )
    return urls


async def _fetch(client: httpx.AsyncClient, url: str) -> tuple[bytes, str, str]:
    """Fetch a single URL's raw body bytes, Content-Type and URL after HTTP redirects.

    Returns raw bytes (not ``response.text``) so the parser's BeautifulSoup can
    detect the page encoding from its ``<meta charset>``. Some legacy sections
    (e.g. /pc/business/) are Shift_JIS with no HTTP charset header, which httpx
    would otherwise mis-decode into mojibake.

    Raises FetchTimeoutError on failure.
    """
    try:
        response = await client.get(url)
        response.raise_for_status()
    except httpx.HTTPError as exc:
        raise FetchTimeoutError(f"failed to fetch {url}") from exc
    return response.content, response.headers.get("content-type", ""), str(response.url)


async def _crawl_url(
    client: httpx.AsyncClient,
    url: str,
    guard: RobotsTxtGuard,
    parser: ContentParser,
    store: S3ContentStore,
) -> tuple[list[ContentChunk], bytes, str | None]:
    """Fetch, parse, and store one URL.

    Returns ``(chunks, raw_html_bytes, refresh_target)``. A redirect stub (an
    immediate meta refresh with no body) is not indexed: it yields no chunks,
    so the diff deletes any it had, and the URL it redirects to.
    """
    if not guard.is_allowed(url):
        logger.info("robots disallowed, skipping", extra={"url": url})
        return [], b"", None

    html, content_type, final_url = await _fetch(client, url)
    if not any(ct in content_type.lower() for ct in _HTML_CONTENT_TYPES):
        logger.info("non-HTML content, skipping", extra={"url": url, "content_type": content_type})
        return [], b"", None

    # Resolve against the URL after any HTTP redirect, as a browser does.
    target = parser.refresh_target(html, final_url)
    if target is not None:
        logger.info("redirect stub, not indexed", extra={"url": url, "target": target})
        return [], html, target

    chunks = parser.parse(html, url)
    url_hash = parser.compute_hash(url)
    for chunk in chunks:
        key = store.build_key(url_hash, chunk.chunk_id)
        await store.put(key, chunk.text)
    return chunks, html, None


_EMBEDDER_BATCH_SIZE = 50  # ~300 KB per batch; Event invocation limit is 1 MB


def _invoke_embedder(result: DiffResult) -> None:
    """Asynchronously invoke EmbedderLambda in batches to stay under the 1 MB Event limit."""
    function_name = os.environ.get("EMBEDDER_FUNCTION_NAME")
    if not function_name:
        logger.warning("EMBEDDER_FUNCTION_NAME unset; skipping embedder invoke")
        return

    upsert_items = [
        {
            "chunkId": c.chunk_id,
            "sourceUrl": c.source_url,
            "index": c.index,
            "text": c.text,
            "contentHash": c.content_hash,
            "title": c.title,
        }
        for c in (*result.added, *result.changed)
    ]
    deletes = list(result.deleted)
    client = boto3.client("lambda")

    # Batch upserts; send deletes only in the first batch.
    batches = list(range(0, max(len(upsert_items), 1), _EMBEDDER_BATCH_SIZE))
    for batch_start in batches:
        upsert_batch = upsert_items[batch_start : batch_start + _EMBEDDER_BATCH_SIZE]
        delete_batch: list[str] = deletes if batch_start == 0 else []
        payload = {"upsert": upsert_batch, "delete": delete_batch}
        client.invoke(
            FunctionName=function_name,
            InvocationType="Event",  # asynchronous
            Payload=json.dumps(payload).encode("utf-8"),
        )
        logger.info(
            "embedder batch invoked",
            extra={
                "batch_start": batch_start,
                "upsert_count": len(upsert_batch),
                "delete_count": len(delete_batch),
            },
        )


async def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """BFS crawler entry point (invoked via :func:`lambda_handler`)."""
    seeds = _target_urls()
    bucket = os.environ["CRAWL_CONTENT_BUCKET"]
    diff_table_name = os.environ["CONTENT_DIFF_TABLE_NAME"]

    parser = ContentParser()
    store = S3ContentStore(bucket=bucket)
    state_store = CrawlStateStore(bucket=bucket)
    diff_table = boto3.resource("dynamodb").Table(diff_table_name)
    differ = DifferEngine(diff_table)

    allowed_hosts: set[str] = {httpx.URL(u).host for u in seeds}
    queue, visited = await _load_state(state_store, seeds)
    queued: set[str] = set(queue)
    guards: dict[str, RobotsTxtGuard] = {}
    all_chunks: list[ContentChunk] = []
    crawled_url_hashes: set[str] = set()
    errors: list[str] = []
    crawled = 0

    async with httpx.AsyncClient(
        timeout=_FETCH_TIMEOUT_SECONDS,
        headers={"User-Agent": USER_AGENT},
        follow_redirects=True,
    ) as client:
        if "chainsLeft" not in event:
            unindexed_urls = await _unindexed_page_urls(diff_table, allowed_hosts)
            sitemap_urls = await _sitemap_page_urls(client, seeds, allowed_hosts, guards, errors)
            queue, visited = _prioritize(queue, visited, unindexed_urls + sitemap_urls)
            queued = set(queue)

        while queue:
            # Gracefully stop 60s before Lambda deadline so Embedder can be invoked.
            if context.get_remaining_time_in_millis() < _TIMEOUT_MARGIN_MS:
                logger.warning(
                    "Lambda timeout approaching — stopping BFS early",
                    extra={"remaining_queue": len(queue)},
                )
                break

            url = queue.popleft()
            if url in visited:
                continue
            visited.add(url)

            guard = await _load_guard(url, guards, errors)
            if guard is None:
                continue

            if not guard.is_allowed(url):
                logger.info("robots disallowed, skipping", extra={"url": url})
                continue

            try:
                chunks, html, target = await _crawl_url(client, url, guard, parser, store)
                all_chunks.extend(chunks)
                crawled += 1
                crawled_url_hashes.add(parser.compute_hash(url))

                # Enqueue discovered same-host links, and the page a stub redirects to.
                links = parser.extract_links(html, url)
                if target is not None:
                    links.append(target)
                for link in links:
                    norm = _normalize_url(link)
                    if (
                        httpx.URL(norm).host in allowed_hosts
                        and norm not in visited
                        and norm not in queued
                    ):
                        queue.append(norm)
                        queued.add(norm)
            except ParseError as exc:
                # Page fetched successfully but yielded no extractable text:
                # treat as a definitive result for diff purposes (its previous
                # chunks, if any, are stale and should be marked deleted).
                crawled_url_hashes.add(parser.compute_hash(url))
                errors.append(f"{url}: {exc.code}: {exc.message}")
            except CrawlerError as exc:
                errors.append(f"{url}: {exc.code}: {exc.message}")

            await asyncio.sleep(random.uniform(_MIN_DELAY_SECONDS, _MAX_DELAY_SECONDS))

    try:
        await state_store.save(queue, visited)
    except S3AccessError:
        # Log but do not re-raise: the next invocation will simply fail to
        # resume and start a fresh cycle, same as today's behaviour.
        logger.exception("failed to save BFS state; next invocation will start a fresh cycle")

    result = await differ.diff(all_chunks, crawled_url_hashes)
    await differ.commit(result)
    if not result.is_empty:
        try:
            _invoke_embedder(result)
        except Exception:
            # Log but do not re-raise: diff is already committed, so the next
            # scheduled crawl will detect no changes and skip Embedder invocation.
            # Re-raising would cause Lambda to fail and AWS to retry from scratch,
            # which corrupts ContentDiff (prior-run chunks get deleted on retry).
            logger.exception("embedder invocation failed; diff committed but not forwarded")

    summary = {
        "crawled": crawled,
        "added": len(result.added),
        "changed": len(result.changed),
        "deleted": len(result.deleted),
        "remaining_queue": len(queue),
        "errors": errors,
    }
    logger.info("crawl finished", extra=summary)
    _maybe_self_continue(event, context, len(queue))
    return summary


def _maybe_self_continue(event: dict[str, Any], context: Any, remaining_queue: int) -> None:
    """Re-invoke this function to go on with the cycle while pages remain.

    Only when invoked with ``{"autoContinue": true}`` (the weekly schedule
    sends it), bounded by ``chainsLeft`` (default :data:`_MAX_CHAINS`). A
    failed re-invoke is logged, not raised: the state is saved, so the next
    weekly run resumes from it, while raising would make Lambda retry the
    whole invocation.
    """
    if not event.get("autoContinue"):
        return
    if remaining_queue <= 0:
        logger.info("auto-continue: queue drained — crawl cycle complete")
        return
    try:
        chains_left = int(event.get("chainsLeft", _MAX_CHAINS))
    except (TypeError, ValueError):
        logger.error("auto-continue: bad chainsLeft — stopping", extra={"event": event})
        return
    if chains_left <= 0:
        logger.warning(
            "auto-continue: chain cap reached — stopping",
            extra={"remaining_queue": remaining_queue},
        )
        return
    try:
        boto3.client("lambda").invoke(
            FunctionName=context.function_name,
            InvocationType="Event",
            Payload=json.dumps({"autoContinue": True, "chainsLeft": chains_left - 1}).encode(),
        )
    except Exception:
        logger.exception(
            "auto-continue: re-invoke failed — the next weekly run resumes",
            extra={"remaining_queue": remaining_queue},
        )
        return
    logger.info(
        "auto-continue: re-invoked self",
        extra={"chains_left": chains_left - 1, "remaining_queue": remaining_queue},
    )


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Synchronous Lambda entry point (wraps the async :func:`handler`)."""
    return asyncio.run(handler(event, context))
