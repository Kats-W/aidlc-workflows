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

Pages outside the knowledge base's scope (see :mod:`src.crawler.scope`) are
not read, and what was stored for them is deleted: the first invocation of a
run deletes every stored page whose URL is out of scope or that no crawl can
produce again (an ``http://`` twin). A page that answers 404/410, or whose URL
HTTP-redirects elsewhere, has its chunks deleted; the redirect target is read
instead. When too many pages of one invocation do so (a site outage or a
maintenance redirect), none of them is deleted.

FAQ articles are not all linked from pages the crawl can read (the FAQ
category lists are addressed by query parameters the crawl drops), so the
first invocation of a run also queues every FAQ id from 1 to past the highest
one stored (:func:`_faq_sweep_urls`). An id with no article answers 200 with a
"not found" notice; that page is not indexed, and if it was stored it is
deleted like a page that answered 404.
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import re
import time
from collections import deque
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse

import boto3
import httpx
from aws_lambda_powertools import Logger

from src.common.errors import (
    CrawlerError,
    DynamoAccessError,
    FetchTimeoutError,
    PageGoneError,
    ParseError,
    S3AccessError,
)
from src.crawler.differ import DifferEngine, DiffResult
from src.crawler.faq_links import FaqLinkLog, FaqLinkLogStore, send_report
from src.crawler.parser import ContentChunk, ContentParser
from src.crawler.reconcile import (
    MAX_STALE_PER_RUN,
    find_unindexed,
    forget,
    mark_unindexed,
    stored_pages,
)
from src.crawler.robots import USER_AGENT, RobotsTxtGuard
from src.crawler.s3_store import S3ContentStore
from src.crawler.scope import drop_reason, judged_on_fetch, skip_reason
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
# Pages of one invocation that answered 404/410 or redirected elsewhere: above
# both this count and this share of the pages fetched, the site is more likely
# down or in maintenance than reorganized, so none of them is deleted.
_VANISHED_MIN_COUNT: int = 20
_VANISHED_MAX_RATIO: float = 0.2
# Delete ids per Embedder invocation (~70 bytes each), far below the 1 MB limit.
_EMBEDDER_DELETE_BATCH_SIZE = 2000
# A restamp entry (id, page version, chunk count) is about 160 bytes.
_EMBEDDER_RESTAMP_BATCH_SIZE = 1000
# Serialized payload bound, with room under the 1 MB asynchronous invoke limit.
_EMBEDDER_PAYLOAD_MAX_BYTES = 900_000
# FAQ articles are read by id, from 1 to this many past the highest id stored,
# so articles published since the last run are read too.
_FAQ_SWEEP_HOST = "help.jibunbank.co.jp"
_FAQ_ID_MARGIN = 300
# Highest id ever swept: a stray stored URL with a huge id must not queue a
# range the crawl cannot finish within its chains.
_FAQ_ID_CEILING = 6000
# What the FAQ host shows, with status 200, for an id with no article.
_FAQ_NOT_FOUND = "ご指定のFAQは削除されたか見つかりません"


class _FaqNotFoundError(Exception):
    """The FAQ host answered that the article does not exist."""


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


def _cap_stale(resend: dict[str, str], stale: set[str]) -> dict[str, str]:
    """Keep the stale chunks of pages picked at random, up to ``MAX_STALE_PER_RUN``.

    A stale chunk is resent to be embedded again, so a large backlog drains
    over runs. Whole pages are picked, as a page is judged only once all its
    chunks carry one version; at random, so pages that keep failing to load
    do not hold the places of the others. Absent chunks are all kept.
    """
    pages: dict[str, list[str]] = {}
    for cid, url in resend.items():
        if cid in stale:
            pages.setdefault(url, []).append(cid)
    if sum(len(ids) for ids in pages.values()) <= MAX_STALE_PER_RUN:
        return resend
    kept: set[str] = set()
    for url in random.sample(sorted(pages), len(pages)):
        if kept and len(kept) + len(pages[url]) > MAX_STALE_PER_RUN:
            continue
        kept.update(pages[url])
    return {cid: url for cid, url in resend.items() if cid not in stale or cid in kept}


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
        stale: set[str] = set()
        missing = await find_unindexed(diff_table, vector_table, stale)
        if not missing:
            return []
        resend = {
            cid: url
            for cid, url in missing.items()
            if _host_of(url) in allowed_hosts
            and _normalize_url(url) == url
            and skip_reason(url) is None
        }
        resend = _cap_stale(resend, stale)
        # A stale chunk is still stored: its row is kept, so that the crawl
        # can send its delete once the page no longer yields it.
        unreachable = sorted(missing.keys() - resend.keys() - stale)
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


async def _out_of_scope_pages(diff_table: Any) -> tuple[set[str], list[str]]:
    """Return stored pages no crawl keeps, and stored pages to judge again.

    The first are url hashes: pages out of scope, or not normalized. A page
    not normalized (``http://``, a dropped query string) is never read again,
    as its normalized twin is read instead, so its chunks would stay forever.

    The second are URLs of stored campaigns and announcements
    (:func:`judged_on_fetch`): read again at the start of the run, as an ended
    campaign often loses the links that led to it, so the crawl would not
    reach it to drop it.

    Never raises: a failure only skips this step for this run.
    """
    try:
        pages = await stored_pages(diff_table)
    except Exception:
        logger.exception("out-of-scope cleanup failed; skipped this run")
        return set(), []
    reasons: dict[str, int] = {}
    hashes: set[str] = set()
    recheck: list[str] = []
    for url_hash, url in pages.items():
        if not url:
            continue  # no URL to judge: keep it rather than guess
        reason = skip_reason(url) or ("not normalized" if _normalize_url(url) != url else None)
        if reason is not None:
            hashes.add(url_hash)
            reasons[reason] = reasons.get(reason, 0) + 1
        elif judged_on_fetch(url):
            recheck.append(url)
    logger.info(
        "out-of-scope stored pages to delete",
        extra={
            "pages": len(hashes),
            "stored_pages": len(pages),
            "by_reason": reasons,
            "to_judge_again": len(recheck),
        },
    )
    return hashes, sorted(recheck)


async def _faq_sweep_urls(diff_table: Any, allowed_hosts: set[str]) -> list[str]:
    """Return the URL of every FAQ id from 1 to :data:`_FAQ_ID_MARGIN` past the highest stored.

    Never raises: a failure, or no FAQ article stored, only skips the sweep
    for this run.
    """
    if _FAQ_SWEEP_HOST not in allowed_hosts:
        if allowed_hosts & _FAQ_HOSTS:
            logger.warning(
                "FAQ sweep: seeds use another FAQ host; skipped",
                extra={"hosts": sorted(allowed_hosts & _FAQ_HOSTS)},
            )
        return []
    try:
        pages = await stored_pages(diff_table)
    except Exception:
        logger.exception("FAQ sweep: failed to read stored pages; skipped this run")
        return []
    prefix = f"https://{_FAQ_SWEEP_HOST}/faq_detail.html?id="
    ids = [
        int(u[len(prefix) :])
        for u in pages.values()
        if u.startswith(prefix) and re.fullmatch(r"[0-9]+", u[len(prefix) :])
    ]
    if not ids:
        logger.warning("FAQ sweep: no FAQ article stored; skipped this run")
        return []
    last = max(ids) + _FAQ_ID_MARGIN
    if last > _FAQ_ID_CEILING:
        logger.error(
            "FAQ sweep: highest stored id is past the ceiling; sweep cut there",
            extra={"highest_stored": max(ids), "ceiling": _FAQ_ID_CEILING},
        )
        last = _FAQ_ID_CEILING
    logger.info("FAQ sweep: queued every FAQ id", extra={"highest_stored": max(ids), "up_to": last})
    return [f"{prefix}{i}" for i in range(1, last + 1)]


async def _fetch(client: httpx.AsyncClient, url: str) -> tuple[bytes, str, str]:
    """Fetch a single URL's raw body bytes, Content-Type and URL after HTTP redirects.

    Returns raw bytes (not ``response.text``) so the parser's BeautifulSoup can
    detect the page encoding from its ``<meta charset>``. Some legacy sections
    (e.g. /pc/business/) are Shift_JIS with no HTTP charset header, which httpx
    would otherwise mis-decode into mojibake.

    Raises PageGoneError on 404/410, FetchTimeoutError on any other failure.
    """
    try:
        response = await client.get(url)
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in (404, 410):
            raise PageGoneError(f"{url} answered {exc.response.status_code}") from exc
        raise FetchTimeoutError(f"failed to fetch {url}") from exc
    except httpx.HTTPError as exc:
        raise FetchTimeoutError(f"failed to fetch {url}") from exc
    return response.content, response.headers.get("content-type", ""), str(response.url)


def _is_missing_faq(url: str, text: str) -> bool:
    """Whether ``url`` is an FAQ page that shows the "not found" notice.

    The FAQ host answers 200 for an id with no article, with an empty
    ``<title>`` and this notice. Only the notice counts: an empty title alone
    could also be a real article whose title the parser failed to read, and
    that article would then be deleted. A page with an empty title and no
    notice is indexed, with a warning.
    """
    if httpx.URL(url).host not in _FAQ_HOSTS:
        return False
    return _FAQ_NOT_FOUND in re.sub(r"\s+", "", text)


async def _crawl_url(
    client: httpx.AsyncClient,
    url: str,
    guard: RobotsTxtGuard,
    parser: ContentParser,
    store: S3ContentStore,
) -> tuple[list[ContentChunk], bytes, str | None]:
    """Fetch, parse, and store one URL.

    Returns ``(chunks, raw_html_bytes, next_url)``. A redirect stub (an
    immediate meta refresh with no body) is not indexed: it yields no chunks,
    so the diff deletes any it had, and the URL it redirects to. A URL that
    HTTP-redirects to another page is not indexed either (the page would be
    stored twice, under both URLs); its next_url is the page redirected to,
    and no html is returned, as its links belong to that page. A page
    :func:`drop_reason` rejects yields no chunks but its html, for its links.
    """
    if not guard.is_allowed(url):
        logger.info("robots disallowed, skipping", extra={"url": url})
        return [], b"", None

    html, content_type, final_url = await _fetch(client, url)
    if not any(ct in content_type.lower() for ct in _HTML_CONTENT_TYPES):
        logger.info("non-HTML content, skipping", extra={"url": url, "content_type": content_type})
        return [], b"", None
    # Compare both in httpx's encoded form, so a non-ASCII path, an upper-case
    # host or ":443" does not look like a redirect.
    moved_to = _normalize_url(str(httpx.URL(final_url)))
    if moved_to != _normalize_url(str(httpx.URL(url))):
        logger.info("redirects to another page, not indexed", extra={"url": url, "to": moved_to})
        return [], b"", moved_to

    # Resolve against the URL after any HTTP redirect, as a browser does.
    target = parser.refresh_target(html, final_url)
    if target is not None:
        logger.info("redirect stub, not indexed", extra={"url": url, "target": target})
        return [], html, target

    chunks = parser.parse(html, url)
    text = "".join(chunk.text for chunk in chunks)
    if _is_missing_faq(url, text):
        raise _FaqNotFoundError(url)
    if httpx.URL(url).host in _FAQ_HOSTS and not chunks[0].title.strip():
        logger.warning(
            "FAQ page with no title and no not-found notice; indexed", extra={"url": url}
        )
    reason = drop_reason(url, chunks[0].title, text)
    if reason is not None:
        logger.info("out of scope, not indexed", extra={"url": url, "reason": reason})
        return [], html, None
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
            "pageVersion": c.page_version,
            "pageChunks": c.page_chunks,
        }
        for c in (*result.added, *result.changed)
    ]
    restamp_items = [
        {
            "chunkId": c.chunk_id,
            "contentHash": c.content_hash,
            "pageVersion": c.page_version,
            "pageChunks": c.page_chunks,
        }
        for c in result.restamped
    ]
    deletes = list(result.deleted)
    client = boto3.client("lambda")

    for payload in _embedder_payloads(upsert_items, deletes, restamp_items):
        client.invoke(
            FunctionName=function_name,
            InvocationType="Event",  # asynchronous
            Payload=json.dumps(payload).encode("utf-8"),
        )
        logger.info(
            "embedder batch invoked",
            extra={
                "upsert_count": len(payload["upsert"]),
                "delete_count": len(payload["delete"]),
                "restamp_count": len(payload.get("restamp", [])),
            },
        )


def _embedder_payloads(
    upserts: list[dict[str, Any]], deletes: list[str], restamps: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Split the diff into Embedder payloads, in order, each under the size limit.

    A payload holds at most 50 upserts, 2,000 deletes and 1,000 restamps, and
    at most :data:`_EMBEDDER_PAYLOAD_MAX_BYTES` once serialized: 50 chunks of
    Japanese text can alone come close to the 1 MB limit.
    """
    kinds: list[tuple[str, list[Any], int]] = [
        ("upsert", upserts, _EMBEDDER_BATCH_SIZE),
        ("delete", deletes, _EMBEDDER_DELETE_BATCH_SIZE),
        ("restamp", restamps, _EMBEDDER_RESTAMP_BATCH_SIZE),
    ]
    sizes = {
        name: [len(json.dumps(item).encode("utf-8")) + 2 for item in items]
        for name, items, _ in kinds
    }
    taken = dict.fromkeys(sizes, 0)
    payloads: list[dict[str, Any]] = []
    while not payloads or any(taken[name] < len(items) for name, items, _ in kinds):
        payload: dict[str, Any] = {"upsert": [], "delete": []}
        empty = used = len(json.dumps(payload)) + len(', "restamp": []')
        for name, items, cap in kinds:
            part: list[Any] = []
            while taken[name] < len(items) and len(part) < cap:
                size = sizes[name][taken[name]]
                # The first item of a payload always goes, so each one holds some.
                if used + size > _EMBEDDER_PAYLOAD_MAX_BYTES and used > empty:
                    break
                part.append(items[taken[name]])
                used += size
                taken[name] += 1
            if part or name != "restamp":
                payload[name] = part
        payloads.append(payload)
    return payloads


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
    # A run that resumes an unfinished cycle does not sweep the FAQ ids again:
    # it would put ~3,000 pages before the pages left over, every week.
    fresh_cycle = not visited
    link_store = FaqLinkLogStore(bucket=bucket)
    link_log = FaqLinkLog() if fresh_cycle else await link_store.load(expected=True)
    queued: set[str] = set(queue)
    guards: dict[str, RobotsTxtGuard] = {}
    all_chunks: list[ContentChunk] = []
    crawled_url_hashes: set[str] = set()
    # Pages that answered 404/410 or redirected elsewhere; deleted at the end
    # unless there are too many of them (see _VANISHED_MIN_COUNT).
    vanished_url_hashes: set[str] = set()
    # FAQ ids with no article. Most were never stored (the sweep reads every
    # id), so only those stored count as vanished.
    missing_faq_hashes: set[str] = set()
    errors: list[str] = []
    gone = 0
    crawled = 0

    async with httpx.AsyncClient(
        timeout=_FETCH_TIMEOUT_SECONDS,
        headers={"User-Agent": USER_AGENT},
        follow_redirects=True,
    ) as client:
        if "chainsLeft" not in event:
            out_of_scope, recheck_urls = await _out_of_scope_pages(diff_table)
            crawled_url_hashes |= out_of_scope
            unindexed_urls = await _unindexed_page_urls(diff_table, allowed_hosts)
            sitemap_urls = await _sitemap_page_urls(client, seeds, allowed_hosts, guards, errors)
            faq_urls = await _faq_sweep_urls(diff_table, allowed_hosts) if fresh_cycle else []
            if not fresh_cycle:
                logger.warning("FAQ sweep: previous cycle unfinished; not swept this run")
            first = unindexed_urls + sitemap_urls + recheck_urls + faq_urls
            in_scope = [u for u in first if skip_reason(u) is None]
            queue, visited = _prioritize(queue, visited, in_scope)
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
            if skip_reason(url) is not None:
                # Queued before the scope rules; anything stored for it was
                # deleted by the first invocation of the run.
                continue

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
                if target is not None and not html:
                    vanished_url_hashes.add(parser.compute_hash(url))
                else:
                    crawled_url_hashes.add(parser.compute_hash(url))

                # Enqueue discovered same-host links, and the page a stub redirects to.
                links = parser.extract_links(html, url) if html else []
                if html:
                    _record_faq_links(link_log, parser, html, url)
                if target is not None:
                    links.append(target)
                for link in links:
                    norm = _normalize_url(link)
                    if (
                        httpx.URL(norm).host in allowed_hosts
                        and norm not in visited
                        and norm not in queued
                        and skip_reason(norm) is None
                    ):
                        queue.append(norm)
                        queued.add(norm)
            except ParseError as exc:
                # Page fetched successfully but yielded no extractable text:
                # treat as a definitive result for diff purposes (its previous
                # chunks, if any, are stale and should be marked deleted).
                crawled_url_hashes.add(parser.compute_hash(url))
                errors.append(f"{url}: {exc.code}: {exc.message}")
            except _FaqNotFoundError:
                missing_faq_hashes.add(parser.compute_hash(url))
                link_log.missing.add(url)
            except PageGoneError as exc:
                gone += 1
                vanished_url_hashes.add(parser.compute_hash(url))
                errors.append(f"{url}: {exc.code}: {exc.message}")
            except CrawlerError as exc:
                errors.append(f"{url}: {exc.code}: {exc.message}")

            await asyncio.sleep(random.uniform(_MIN_DELAY_SECONDS, _MAX_DELAY_SECONDS))

    # Before the state: once the state marks these pages visited, they are
    # not read again this cycle, so their links must already be kept, and a
    # finished cycle's report already sent, whatever fails after this.
    await _report_dead_faq_links(link_log, link_store, cycle_done=not queue)

    try:
        await state_store.save(queue, visited)
    except S3AccessError:
        # Log but do not re-raise: the next invocation will simply fail to
        # resume and start a fresh cycle, same as today's behaviour.
        logger.exception("failed to save BFS state; next invocation will start a fresh cycle")

    # An FAQ id with no article counts as fetched only if it was stored: the
    # ~1,500 ids that never held one would otherwise raise the threshold below
    # until a whole run of stored articles could vanish unnoticed.
    missing_stored: set[str] = set()
    if missing_faq_hashes:
        try:
            missing_stored = missing_faq_hashes & await differ.stored_page_hashes()
        except DynamoAccessError:
            logger.exception("failed to read stored pages; FAQ articles not found kept this run")
    vanished_url_hashes |= missing_stored
    fetched = crawled + gone + len(missing_stored)
    if len(vanished_url_hashes) > max(_VANISHED_MIN_COUNT, _VANISHED_MAX_RATIO * fetched):
        logger.error(
            "too many pages gone or redirected — none deleted this run",
            extra={"vanished": len(vanished_url_hashes), "fetched": fetched},
        )
    else:
        crawled_url_hashes |= vanished_url_hashes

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
        "restamped": len(result.restamped),
        "remaining_queue": len(queue),
        "faq_not_found": len(missing_faq_hashes),
        "faq_not_found_stored": len(missing_stored),
        "errors": errors,
    }
    logger.info("crawl finished", extra=summary)
    _maybe_self_continue(event, context, len(queue))
    return summary


def _record_faq_links(log: FaqLinkLog, parser: ContentParser, html: bytes, page: str) -> None:
    """Record ``page``'s links to FAQ articles, by their normalized URL."""
    for link, text in parser.link_texts(html, page):
        parsed = httpx.URL(_normalize_url(link))
        if (
            parsed.host in _FAQ_HOSTS
            and parsed.path == "/faq_detail.html"
            and parsed.params.get("id")
        ):
            # Recorded under the host the sweep reads, where "not found" is seen.
            log.add_link(str(parsed.copy_with(host=_FAQ_SWEEP_HOST)), page, text)


async def _report_dead_faq_links(
    log: FaqLinkLog, store: FaqLinkLogStore, *, cycle_done: bool
) -> None:
    """Keep the log for the next invocation, or, when the cycle is done, report and clear it."""
    if not cycle_done:
        await store.save(log)
        return
    dead = log.dead_links()
    if dead:
        send_report(dead, incomplete=log.incomplete)
    elif log.incomplete:
        logger.warning("no dead links to FAQ articles found, but this cycle's record is incomplete")
    else:
        logger.info("no dead links to FAQ articles this cycle")
    await store.save(FaqLinkLog())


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
