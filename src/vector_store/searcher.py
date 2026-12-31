"""Cosine-similarity vector search with a /tmp warm cache.

:class:`CosineSimilaritySearcher` loads the full corpus from the VectorStore
table once per cold start, then caches the embedding matrix + metadata under
``/tmp`` for ``CACHE_TTL_SECONDS``. The cache is persisted as a numpy ``.npy``
file plus JSON metadata — **never pickle** — to avoid arbitrary-code-execution
risk on cache load.
"""

from __future__ import annotations

import itertools
import json
import os
import re
import time
from dataclasses import dataclass
from datetime import date
from typing import Any

import numpy as np
from aws_lambda_powertools import Logger

from src.common.errors import SearchError
from src.vector_store.store import VectorStore
from src.vector_store.time_bound import (
    has_expired,
    is_archive,
    is_running,
    is_time_bound,
    today_jst,
)
from src.vector_store.vector_cache_store import VectorCacheS3Store, build_matrix_and_meta

logger = Logger()

#: Cache file locations (Lambda's writable /tmp).
CACHE_VECTORS: str = "/tmp/vectors.npy"
CACHE_META: str = "/tmp/vectors_meta.json"
CACHE_TS: str = "/tmp/vectors_ts.txt"


@dataclass(frozen=True, slots=True)
class SearchHit:
    """A single search result.

    Attributes:
        chunk_id: Identifier of the matched chunk.
        source_url: Page the chunk came from.
        text: The chunk's text (for RAG context assembly).
        score: Cosine similarity in ``[-1.0, 1.0]``.
    """

    chunk_id: str
    source_url: str
    text: str
    score: float
    title: str = ""


#: Per-source relevance weights applied on top of cosine similarity when ranking.
#: Canonical rate/fee/product/FAQ pages carry the authoritative, dated figures and
#: should outrank general explanatory column articles and time-bound campaign
#: pages for factual questions (rates, fees, procedures).
_SOURCE_WEIGHT_RULES: tuple[tuple[str, float], ...] = (
    ("/interest_and_commission/", 1.20),
    ("/products/", 1.12),
    ("help.jibunbank.co.jp", 1.10),
    ("/campaign/", 0.70),
    # /program/, /landing/ and /fair/ pages are down-weighted less than
    # campaigns: many describe standing programs (e.g. au PAY 連携優遇) with no
    # stated period, and the ended ones are dropped by their period (see
    # time_bound). Undated stale pages still rank below the canonical pages.
    ("/program/", 0.85),
    ("/landing/", 0.85),
    ("/fair/", 0.85),
    # Time-bound announcements / news (e.g. historical rate-change notices) must
    # not outrank the current rate pages for factual questions.
    ("/announcement/", 0.68),
    ("/corporate/news/", 0.70),
    ("/column/", 0.88),
)


#: Chunks of one time-bound page read to find its period (bounds the extra
#: reads). The dev corpus has at most 26 chunks on such a page.
MAX_PAGE_CHUNKS_FOR_PERIOD: int = 60

#: Characters each crawler chunk repeats from the end of the one before it
#: (``src.crawler.parser.DEFAULT_OVERLAP_CHARS``).
_CHUNK_OVERLAP: int = 200

_CHUNK_INDEX = re.compile(r"#([0-9]+)")

#: Put between chunks that do not run on: no date pattern reads across it
#: (whitespace alone would let a range's start and end join up).
_CHUNK_GAP = "\n。\n"


def _chunk_index(chunk_id: str) -> int | None:
    """Return a chunk's place on its page (``{url_hash}#{index}``), or None."""
    _, sep, tail = chunk_id.rpartition("#")
    return int(tail) if sep and _CHUNK_INDEX.fullmatch("#" + tail) else None


def _chunk_order(chunk_id: str) -> int:
    index = _chunk_index(chunk_id)
    return -1 if index is None else index


def _numbered_without_gaps(chunk_ids: list[str]) -> bool:
    """Whether numbered chunk ids run #0, #1, … with none missing.

    A missing number is a chunk the index does not hold, so the page cannot be
    read whole. Unnumbered ids cannot show a gap and pass.
    """
    numbers = [n for n in (_chunk_index(c) for c in chunk_ids) if n is not None]
    return sorted(numbers) == list(range(len(numbers)))


def _join_page(chunks: list[tuple[str, str]]) -> str:
    """Put a page back together from its ``(chunk_id, text)`` chunks, in order.

    Judged chunk by chunk, a sentence cut at a chunk's end (「…までに口座」)
    reads differently from its whole copy in the next chunk: a period that
    points readers to another page would count as this page's own period. So
    the overlap is removed where the crawler made one: between chunks numbered
    one after the other whose shared text is exactly the crawler's overlap.
    Any other pair (a chunk missing in between, an unnumbered chunk) is joined
    by ``_CHUNK_GAP``, so no text is lost and no date is read across them.
    """
    if not chunks:
        return ""
    parts = [chunks[0][1]]
    for (prev_id, prev), (next_id, nxt) in itertools.pairwise(chunks):
        a, b = _chunk_index(prev_id), _chunk_index(next_id)
        overlaps = (
            a is not None
            and b == a + 1
            and len(prev) >= _CHUNK_OVERLAP
            and len(nxt) > _CHUNK_OVERLAP
            and prev[-_CHUNK_OVERLAP:] == nxt[:_CHUNK_OVERLAP]
        )
        parts.append(nxt[_CHUNK_OVERLAP:] if overlaps else _CHUNK_GAP + nxt)
    return "".join(parts)


#: Upper bound on candidates examined to fill ``top_k`` past expired offers.
#: Bounded so one query cannot read the whole table; a result ranked beyond
#: this many expired offers would be far below the relevance threshold anyway.
MAX_SEARCH_CANDIDATES: int = 200


#: Words that mark a question about campaigns. Such a question is about the
#: campaign pages themselves, so they are ranked without their down-weight.
_CAMPAIGN_WORDS: tuple[str, ...] = ("キャンペーン",)

#: Weight of a running ``/campaign/`` page for a campaign question: level with
#: the product pages, so a live campaign page can outrank the product page that
#: only mentions it. Only a page none of whose stated periods has ended gets
#: it (see ``time_bound.is_running``): a page whose entry has closed but which
#: states a later payout period keeps its down-weight. Ended campaigns are
#: still dropped by their period.
CAMPAIGN_QUERY_WEIGHT: float = 1.12


def is_campaign_query(text: str) -> bool:
    """Return whether ``text`` asks about campaigns."""
    return any(word in text for word in _CAMPAIGN_WORDS)


def source_weight(source_url: str) -> float:
    """Return the ranking weight for ``source_url`` (1.0 if no rule matches)."""
    for needle, weight in _SOURCE_WEIGHT_RULES:
        if needle in source_url:
            return weight
    return 1.0


class CosineSimilaritySearcher:
    """Cosine top-k search over the VectorStore corpus with /tmp caching."""

    CACHE_TTL_SECONDS: int = 900  # 15 minutes

    def __init__(self, store: VectorStore, cache_store: VectorCacheS3Store | None = None) -> None:
        self._store = store
        self._cache_store = cache_store
        self._mem_matrix: np.ndarray | None = None
        self._mem_meta: list[dict[str, Any]] | None = None
        self._mem_ts: float = 0.0
        # Per-corpus ranking data, rebuilt when the loaded metadata changes.
        self._index_for: list[dict[str, Any]] | None = None
        self._weights: np.ndarray = np.empty(0, dtype=np.float32)
        self._archived: np.ndarray = np.empty(0, dtype=bool)
        self._campaign: np.ndarray = np.empty(0, dtype=bool)
        self._page_chunks: dict[str, list[str]] = {}
        # Expiry verdict per time-bound page, valid for ``_verdict_day`` and the
        # loaded corpus; saves rereading a page's chunks on every search.
        self._page_expired: dict[str, bool] = {}
        self._page_running: dict[str, bool] = {}
        self._verdict_day: date | None = None

    def _corpus_index(self, meta: list[dict[str, Any]]) -> None:
        """Cache source weights, the archive mask and each page's chunk ids."""
        if self._index_for is meta:
            return
        urls = [m.get("sourceUrl", "") for m in meta]
        self._weights = np.fromiter(
            (source_weight(u) for u in urls), dtype=np.float32, count=len(meta)
        )
        self._archived = np.fromiter((is_archive(u) for u in urls), dtype=bool, count=len(meta))
        self._campaign = np.fromiter(
            ("/campaign/" in u for u in urls), dtype=bool, count=len(meta)
        )
        pages: dict[str, list[str]] = {}
        for url, m in zip(urls, meta, strict=True):
            if is_time_bound(url):
                pages.setdefault(url, []).append(m["chunkId"])
        # In page order, so the first chunks read are the page's first ones.
        for ids in pages.values():
            ids.sort(key=_chunk_order)
        self._page_chunks = pages
        self._page_expired = {}
        self._page_running = {}
        self._index_for = meta

    async def search(
        self,
        query_vec: list[float],
        top_k: int = 5,
        today: date | None = None,
        campaign_query: bool = False,
    ) -> list[SearchHit]:
        """Return the ``top_k`` most cosine-similar chunks to ``query_vec``.

        Archived pages (an ``/old/`` path segment) are never returned, nor are
        time-bound pages (campaigns, programs, landing pages) whose stated
        periods, read across all of the page's chunks, have all ended before
        ``today`` (default: today in JST).

        With ``campaign_query`` (see :func:`is_campaign_query`), running
        ``/campaign/`` pages are weighted :data:`CAMPAIGN_QUERY_WEIGHT` instead
        of their down-weight.

        Raises:
            SearchError: If the query is malformed or the corpus is empty.
        """
        if not query_vec:
            raise SearchError("query vector is empty")

        matrix, meta = await self._load_vectors()
        if matrix.size == 0:
            return []

        query = np.asarray(query_vec, dtype=np.float32)
        if query.shape[0] != matrix.shape[1]:
            raise SearchError(
                f"query dim {query.shape[0]} != corpus dim {matrix.shape[1]}"
            )

        # Rank by cosine score reweighted by source authority so the canonical
        # rate/product/FAQ pages outrank general column articles and campaign
        # pages for factual questions. The reported hit score stays the raw
        # cosine (used by the pipeline's MIN_HIT_SCORE relevance filter).
        scores = self._cosine_scores(matrix, query)
        self._corpus_index(meta)
        # This corpus's ranking data, held for the whole search: another search
        # may install a new corpus while this one awaits a read.
        weights, campaign, archived = self._weights, self._campaign, self._archived
        page_chunks = self._page_chunks
        base = scores * weights
        base[archived] = -np.inf
        ranked = base.copy()
        if campaign_query:
            ranked[campaign & ~archived] = scores[campaign & ~archived] * CAMPAIGN_QUERY_WEIGHT

        # Expired offers are only known once their text is read, so candidates
        # are screened in growing batches until ``top_k`` hits are found.
        limit = max(MAX_SEARCH_CANDIDATES, top_k)
        candidates = self._top_k_indices(ranked, limit)
        if campaign_query:
            # The boost may be taken back below, so the pages that lead without
            # it stay candidates too.
            candidates = list(dict.fromkeys(candidates + self._top_k_indices(base, limit)))
        order = [i for i in candidates if not archived[i]]
        day = today or today_jst()
        if day != self._verdict_day:
            self._page_expired = {}
            self._page_running = {}
            self._verdict_day = day
        # This search's verdicts: the cached ones plus any judged now.
        page_expired = dict(self._page_expired)
        page_running = dict(self._page_running)
        if campaign_query:
            # The boost is only for running campaigns, so the candidates'
            # campaign pages are judged first and the others lose it.
            boosted = {meta[i].get("sourceUrl", "") for i in order if campaign[i]}
            await self._judge(boosted, meta, page_chunks, day, page_expired, page_running)
            for i in order:
                if campaign[i] and not page_running.get(meta[i].get("sourceUrl", ""), False):
                    ranked[i] = base[i]
            order.sort(key=lambda i: -float(ranked[i]))
        hits: list[SearchHit] = []
        expired = 0
        pos, batch_size = 0, top_k * 3 + 5
        while pos < len(order) and len(hits) < top_k:
            batch = order[pos : pos + batch_size]
            pos += len(batch)
            batch_size *= 2
            found, dropped = await self._screen(
                batch, meta, page_chunks, scores, day, page_expired, page_running
            )
            hits.extend(found[: top_k - len(hits)])
            expired += dropped
        logger.info(
            "search complete",
            extra={"top_k": top_k, "hits": len(hits), "expired_dropped": expired},
        )
        return hits

    async def _judge(
        self,
        pages: set[str],
        meta: list[dict[str, Any]],
        page_chunks: dict[str, list[str]],
        day: date,
        page_expired: dict[str, bool],
        page_running: dict[str, bool],
        extra: list[str] | None = None,
    ) -> dict[str, dict[str, str]]:
        """Judge the time-bound ``pages`` not yet judged; return the texts read.

        Reads each new page's chunks (plus the ``extra`` chunk ids) and records
        whether its periods have all ended (``page_expired``) or none has
        (``page_running``). These hold this search's verdicts; complete ones
        are also cached on the searcher for later searches. A page counts as
        running only when all of its chunks were read: an unread chunk may
        state a period that has ended.
        """
        new_pages = {u for u in pages if is_time_bound(u) and u not in page_expired}
        page_ids = {
            page: page_chunks.get(page, [])[:MAX_PAGE_CHUNKS_FOR_PERIOD] for page in new_pages
        }
        wanted = (extra or []) + [cid for ids in page_ids.values() for cid in ids]
        if not wanted:
            return {}
        texts = await self._store.batch_get_texts(list(dict.fromkeys(wanted)))
        for page, ids in page_ids.items():
            page_text = _join_page(
                [(cid, texts[cid].get("text", "")) for cid in ids if cid in texts]
            )
            whole = (
                len(page_chunks.get(page, [])) <= MAX_PAGE_CHUNKS_FOR_PERIOD
                and all(texts.get(cid, {}).get("text", "").strip() for cid in ids)
                and _numbered_without_gaps(ids)
            )
            # From part of a page neither verdict is sure: an unread chunk may
            # state a period still open (so not expired) or one that has ended
            # (so not running). The page is kept and not boosted.
            page_expired[page] = whole and has_expired(page_text, day)
            page_running[page] = whole and is_running(page_text, day)
            # Cache only a verdict from the whole page (the page is read again
            # next time), and only if no other search has since moved the cache
            # to another day or corpus while this one awaited the read.
            if (
                whole
                and self._verdict_day == day
                and self._index_for is meta
            ):
                self._page_expired[page] = page_expired[page]
                self._page_running[page] = page_running[page]
        return texts

    async def _screen(
        self,
        batch: list[int],
        meta: list[dict[str, Any]],
        page_chunks: dict[str, list[str]],
        scores: np.ndarray,
        day: date,
        page_expired: dict[str, bool],
        page_running: dict[str, bool],
    ) -> tuple[list[SearchHit], int]:
        """Read ``batch``'s texts and return its hits minus expired offers.

        A page states its period once (often in its first chunk), so a
        time-bound page is judged on all of its chunks, not only the one that
        matched (see :meth:`_judge`).
        """
        urls = {i: meta[i].get("sourceUrl", "") for i in batch}
        texts = await self._judge(
            set(urls.values()),
            meta,
            page_chunks,
            day,
            page_expired,
            page_running,
            extra=[meta[i]["chunkId"] for i in batch],
        )
        hits: list[SearchHit] = []
        dropped = 0
        for i in batch:
            if page_expired.get(urls[i], False):
                dropped += 1
                continue
            entry = texts.get(meta[i]["chunkId"], {})
            hits.append(
                SearchHit(
                    chunk_id=meta[i]["chunkId"],
                    source_url=urls[i],
                    text=entry.get("text", ""),
                    score=float(scores[i]),
                    title=entry.get("title", ""),
                )
            )
        return hits, dropped

    async def _load_vectors(self) -> tuple[np.ndarray, list[dict[str, Any]]]:
        """Load the corpus from memory, /tmp, S3, or DynamoDB (in priority order)."""
        if self._mem_matrix is not None and self._mem_meta is not None:
            if (time.time() - self._mem_ts) < self.CACHE_TTL_SECONDS:
                return self._mem_matrix, self._mem_meta
            self._mem_matrix = None
            self._mem_meta = None

        if self._is_cache_valid():
            try:
                matrix = np.load(CACHE_VECTORS)
                with open(CACHE_META, encoding="utf-8") as fh:
                    meta = json.load(fh)
                logger.debug("vector cache hit", extra={"rows": len(meta)})
                self._mem_matrix = matrix
                self._mem_meta = meta
                self._mem_ts = time.time()
                return matrix, meta
            except (OSError, ValueError, json.JSONDecodeError) as exc:
                logger.warning("vector cache load failed, refreshing", extra={"error": str(exc)})

        if self._cache_store is not None:
            logger.info("s3 vector cache not in /tmp, returning empty corpus")
            return np.empty((0, 0), dtype=np.float32), []

        items = await self._store.scan_all()
        matrix, meta = build_matrix_and_meta(items)
        self._write_cache(matrix, meta)
        self._mem_matrix = matrix
        self._mem_meta = meta
        self._mem_ts = time.time()
        return matrix, meta

    async def ensure_cache_loaded(self) -> None:
        """Download the S3 vector cache to ``/tmp`` if not already present.

        Call this *outside* the pipeline timeout so the download runs to
        completion on cold start (~15-20 s). Subsequent warm invocations
        find ``/tmp`` valid and skip this entirely.
        """
        if self._is_cache_valid() or self._cache_store is None:
            return
        try:
            matrix, meta = await self._cache_store.read()
            if matrix.shape[0] == len(meta):
                self._write_cache(matrix, meta)
                self._mem_matrix = matrix
                self._mem_meta = meta
                self._mem_ts = time.time()
                logger.info("cache pre-warmed to /tmp", extra={"rows": len(meta)})
            else:
                logger.warning("cache pre-warm row mismatch")
        except Exception as exc:
            logger.warning("cache pre-warm failed", extra={"error": str(exc)})

    def _is_cache_valid(self) -> bool:
        """Return True when all cache files exist and are within the TTL."""
        if not (
            os.path.exists(CACHE_TS)
            and os.path.exists(CACHE_VECTORS)
            and os.path.exists(CACHE_META)
        ):
            return False
        try:
            with open(CACHE_TS, encoding="utf-8") as fh:
                ts = float(fh.read().strip())
        except (OSError, ValueError):
            return False
        return (time.time() - ts) < self.CACHE_TTL_SECONDS

    def _write_cache(self, matrix: np.ndarray, meta: list[dict[str, Any]]) -> None:
        """Persist the corpus to /tmp as .npy + JSON (never pickle)."""
        try:
            np.save(CACHE_VECTORS, matrix)
            with open(CACHE_META, "w", encoding="utf-8") as fh:
                json.dump(meta, fh, ensure_ascii=False)
            with open(CACHE_TS, "w", encoding="utf-8") as fh:
                fh.write(str(time.time()))
        except OSError as exc:
            # A cache write failure must not break search; just log it.
            logger.warning("failed to write vector cache", extra={"error": str(exc)})

    @staticmethod
    def _cosine_scores(matrix: np.ndarray, query: np.ndarray) -> np.ndarray:
        """Return the cosine similarity of every row in ``matrix`` to ``query``."""
        query_norm = np.linalg.norm(query)
        row_norms = np.linalg.norm(matrix, axis=1)
        denom = row_norms * query_norm
        # Avoid divide-by-zero: zero-norm rows score 0.
        with np.errstate(divide="ignore", invalid="ignore"):
            scores = np.where(denom > 0, (matrix @ query) / denom, 0.0)
        return scores

    def _cosine_top_k(self, matrix: np.ndarray, query: np.ndarray, k: int) -> list[int]:
        """Return the indices of the ``k`` highest cosine-scoring rows (descending)."""
        return self._top_k_indices(self._cosine_scores(matrix, query), k)

    @staticmethod
    def _top_k_indices(scores: np.ndarray, k: int) -> list[int]:
        """Return the indices of the ``k`` highest values in ``scores`` (descending)."""
        k = min(k, scores.shape[0])
        if k <= 0:
            return []
        # argpartition for top-k, then sort that slice descending.
        partition = np.argpartition(scores, -k)[-k:]
        ordered = partition[np.argsort(scores[partition])[::-1]]
        return [int(i) for i in ordered]
