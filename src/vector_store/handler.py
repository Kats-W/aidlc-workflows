"""EmbedderLambda entry point (US-2.2 diff embedding).

Receives a diff payload from the CrawlerLambda — chunks to upsert (with text)
and chunk ids to delete — embeds each upsert chunk with Titan v2, and
reconciles the VectorStore table. Chunks whose text is unchanged but whose
page changed are only restamped with the page's new version. The payload may
be passed directly (small diffs) or reference S3 (large diffs); both forms are
supported.

Each batch incrementally patches the S3 vector cache with its own upserts and
deletes — O(batch size), independent of corpus size.
"""

from __future__ import annotations

import asyncio
import os
from typing import Any

import numpy as np
from aws_lambda_powertools import Logger

from src.common.bedrock_client import BedrockClient
from src.common.errors import DynamoAccessError, S3AccessError
from src.crawler.parser import ContentChunk
from src.crawler.s3_store import S3ContentStore
from src.vector_store.store import VectorStore
from src.vector_store.vector_cache_store import VectorCacheS3Store

logger = Logger()


async def _resolve_payload(event: dict[str, Any], store: S3ContentStore | None) -> dict[str, Any]:
    """Return the diff payload, dereferencing an S3 pointer when present."""
    ref = event.get("s3Ref")
    if ref and store is not None:
        import json

        body = await store.get(ref)
        loaded: dict[str, Any] = json.loads(body)
        return loaded
    return event


def _to_chunk(item: dict[str, Any]) -> ContentChunk:
    """Build a :class:`ContentChunk` from a payload upsert entry."""
    return ContentChunk(
        chunk_id=item["chunkId"],
        source_url=item.get("sourceUrl", ""),
        index=int(item.get("index", 0)),
        text=item.get("text", ""),
        content_hash=item.get("contentHash", ""),
        title=item.get("title", ""),
        page_version=item.get("pageVersion", ""),
        page_chunks=int(item.get("pageChunks", 0)),
    )


async def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Async embedder entry point (invoked via :func:`lambda_handler`)."""
    bucket = os.environ.get("CRAWL_CONTENT_BUCKET")
    store = S3ContentStore(bucket=bucket) if bucket else None
    payload = await _resolve_payload(event, store)

    vector_store = VectorStore()
    bedrock = BedrockClient()

    upserts = [_to_chunk(i) for i in payload.get("upsert", [])]
    deletes = [str(c) for c in payload.get("delete", [])]
    restamps = payload.get("restamp", [])

    upserted = 0
    vectors: dict[str, np.ndarray] = {}
    for chunk in upserts:
        vector = await bedrock.embed(chunk.text)
        await vector_store.upsert(chunk, vector)
        vectors[chunk.chunk_id] = np.asarray(vector, dtype=np.float32)
        upserted += 1

    for chunk_id in deletes:
        await vector_store.delete(chunk_id)

    if bucket and (upserts or deletes):
        try:
            cache_upserts = [
                (chunk.chunk_id, chunk.source_url, vectors[chunk.chunk_id])
                for chunk in upserts
                if chunk.chunk_id in vectors
            ]
            await VectorCacheS3Store(bucket=bucket).patch(cache_upserts, deletes)
        except S3AccessError as exc:
            logger.warning("vector cache patch failed", extra={"error": str(exc)})

    # Restamps go last, and one that fails is only logged: a failure must not
    # keep the chunks embedded above out of the vector cache, nor have the
    # whole event retried. Reconcile resends a chunk left with an old version.
    restamped = 0
    for entry in restamps:
        try:
            if await vector_store.restamp(
                str(entry["chunkId"]),
                str(entry.get("contentHash", "")),
                str(entry["pageVersion"]),
                int(entry["pageChunks"]),
            ):
                restamped += 1
        except DynamoAccessError as exc:
            logger.warning(
                "restamp failed", extra={"chunk_id": entry.get("chunkId"), "error": str(exc)}
            )

    summary = {"upserted": upserted, "deleted": len(deletes), "restamped": restamped}
    logger.info("embedder finished", extra=summary)
    return summary


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Synchronous Lambda entry point (wraps the async :func:`handler`)."""
    return asyncio.run(handler(event, context))
