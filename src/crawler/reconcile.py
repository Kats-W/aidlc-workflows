"""Find chunks the crawler believes are indexed but the search index lacks.

The crawler sends a chunk to the Embedder only when the ContentDiff table says
it is new or changed. If an Embedder run once failed to store a chunk, the
ContentDiff row still records it as known, so the chunk is never sent again
and stays missing from the VectorStore for good.

:func:`find_unindexed` compares the two tables. For a missing chunk the
caller does not delete its row (a row is what lets a later crawl send the
delete when the page no longer yields the chunk); :func:`mark_unindexed`
overwrites its hash with :data:`UNINDEXED`, so the next crawl of the page
classifies the chunk as changed and sends it again. Rows that no crawl can
produce again (e.g. an ``http://`` URL, now always crawled as https) are
deleted with :func:`forget`: they are not in the VectorStore either.

A chunk stored with another page version than its ContentDiff row counts as
missing too: an Embedder run failed to write the page's new version onto it,
so the page would hold chunks of two fetches for good, and its period would
never be judged (see ``src.vector_store.searcher``).
"""

from __future__ import annotations

import asyncio
from typing import Any

from aws_lambda_powertools import Logger
from botocore.exceptions import ClientError

from src.common.errors import DynamoAccessError

logger = Logger()

#: Above this share of ContentDiff missing from the VectorStore, something is
#: more likely wrong with the comparison (wrong table, partial scan) than with
#: the index, so nothing is marked or deleted.
MAX_MISSING_RATIO: float = 0.05
#: Chunks stored with a page version behind ContentDiff's, resent per run.
MAX_STALE_PER_RUN: int = 500
#: ContentDiff hash marking a chunk to be sent again; no real SHA-256 equals it.
UNINDEXED: str = "unindexed"
#: Parallel scan segments per table.
_SEGMENTS: int = 4


def _scan(table: Any, projection: str, segment: int = 0) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    kwargs: dict[str, Any] = {
        "ProjectionExpression": projection,
        "Segment": segment,
        "TotalSegments": _SEGMENTS,
    }
    try:
        while True:
            response = table.scan(**kwargs)
            items.extend(response.get("Items", []))
            last_key = response.get("LastEvaluatedKey")
            if not last_key:
                return items
            kwargs["ExclusiveStartKey"] = last_key
    except ClientError as exc:
        raise DynamoAccessError("failed to scan table for reconcile") from exc


async def find_unindexed(
    diff_table: Any, vector_table: Any, stale_ids: set[str] | None = None
) -> dict[str, str] | None:
    """Return ``{chunkId: sourceUrl}`` for ContentDiff chunks the VectorStore lacks.

    A chunk it lacks is absent from it, or stored there with another page
    version than its ContentDiff row records. Of the latter, at most
    :data:`MAX_STALE_PER_RUN` are returned a run, and they do not count toward
    :data:`MAX_MISSING_RATIO`: a lost batch of version writes (up to 1,000
    chunks) must not stop the repair of chunks that are absent.

    Returns ``None`` (and logs why) when the result looks implausible: an
    empty VectorStore, or more than :data:`MAX_MISSING_RATIO` of ContentDiff
    absent. Raises :class:`DynamoAccessError` if a scan fails.

    The ids returned that the VectorStore does hold (the stale ones) are added
    to ``stale_ids``: their rows must not be forgotten, or the VectorStore
    chunk would be left with no row to delete it by.
    """
    diff_parts = [
        asyncio.to_thread(_scan, diff_table, "chunkId, sourceUrl, contentHash, pageVersion", i)
        for i in range(_SEGMENTS)
    ]
    vector_parts = [
        asyncio.to_thread(_scan, vector_table, "chunkId, pageVersion", i) for i in range(_SEGMENTS)
    ]
    parts = await asyncio.gather(*diff_parts, *vector_parts)
    diff_items = [item for part in parts[:_SEGMENTS] for item in part]
    vector_items = [item for part in parts[_SEGMENTS:] for item in part]
    indexed = {item["chunkId"]: item.get("pageVersion", "") for item in vector_items}
    # A row with no version predates page versions: only presence is compared.
    # A row marked by an earlier run whose chunk is stored was stale then (it
    # lost its version when marked): it stays to be resent until it is read.
    stale = {
        item["chunkId"]: item.get("sourceUrl", "")
        for item in diff_items
        if item["chunkId"] in indexed
        and (
            item.get("contentHash") == UNINDEXED
            or (item.get("pageVersion") and indexed[item["chunkId"]] != item["pageVersion"])
        )
    }
    missing = {
        item["chunkId"]: item.get("sourceUrl", "")
        for item in diff_items
        if item["chunkId"] not in indexed
    }
    # Rows marked by an earlier run and still missing: their page has not been
    # read successfully since (fetch failure, robots) or the Embedder keeps failing.
    still_marked = sum(
        1
        for item in diff_items
        if item["chunkId"] in missing and item.get("contentHash") == UNINDEXED
    )
    stats = {
        "content_diff": len(diff_items),
        "vector_store": len(indexed),
        "missing": len(missing),
        "stale_version": len(stale),
        "already_marked": still_marked,
    }
    if diff_items and not indexed:
        logger.error("reconcile: VectorStore scan returned nothing — skipped", extra=stats)
        return None
    if diff_items and len(missing) > MAX_MISSING_RATIO * len(diff_items):
        logger.error("reconcile: too many chunks missing — skipped", extra=stats)
        return None
    logger.info("reconcile: compared ContentDiff with VectorStore", extra=stats)
    # Resent chunks are embedded again, so a large backlog drains over runs.
    resent_stale = dict(sorted(stale.items())[:MAX_STALE_PER_RUN])
    if stale_ids is not None:
        stale_ids.update(resent_stale)
    return missing | resent_stale


async def mark_unindexed(diff_table: Any, rows: dict[str, str]) -> None:
    """Overwrite the hash of these ``{chunkId: sourceUrl}`` rows with :data:`UNINDEXED`."""

    def _put() -> None:
        try:
            with diff_table.batch_writer() as batch:
                for chunk_id, source_url in sorted(rows.items()):
                    batch.put_item(
                        Item={
                            "chunkId": chunk_id,
                            "sourceUrl": source_url,
                            "contentHash": UNINDEXED,
                        }
                    )
        except ClientError as exc:
            raise DynamoAccessError("failed to mark ContentDiff rows") from exc

    await asyncio.to_thread(_put)


async def forget(diff_table: Any, chunk_ids: list[str]) -> None:
    """Delete these ContentDiff rows (ones no crawl can produce again)."""

    def _delete() -> None:
        try:
            with diff_table.batch_writer() as batch:
                for chunk_id in chunk_ids:
                    batch.delete_item(Key={"chunkId": chunk_id})
        except ClientError as exc:
            raise DynamoAccessError("failed to delete ContentDiff rows") from exc

    await asyncio.to_thread(_delete)


async def stored_pages(diff_table: Any) -> dict[str, str]:
    """Return ``{url_hash: sourceUrl}`` for every page ContentDiff holds chunks of.

    ``url_hash`` is the part of the chunk id before ``#``, so passing it to the
    differ as crawled (with no chunks) deletes all of that page's chunks.
    Raises :class:`DynamoAccessError` if a scan fails.
    """
    parts = await asyncio.gather(
        *[asyncio.to_thread(_scan, diff_table, "chunkId, sourceUrl", i) for i in range(_SEGMENTS)]
    )
    return {
        item["chunkId"].split("#", 1)[0]: item.get("sourceUrl", "")
        for part in parts
        for item in part
    }
