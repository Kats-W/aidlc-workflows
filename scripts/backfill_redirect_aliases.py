#!/usr/bin/env python
"""One-off: replace redirect-stub chunks with their targets, carrying the stub names.

Before the crawler followed ``<meta http-equiv="refresh">``, every redirect stub
was indexed as one chunk holding nothing but its title (e.g. 「au PAY 連携優遇
プログラム」, which redirects to まとめて金利優遇). Such a chunk ranks high for a
question naming the old page but gives the model nothing to answer from.

This script does once what the fixed crawler now does on every crawl:

  1. Find candidate stubs: pages stored as a single short chunk.
  2. Fetch each one; a page with a meta refresh to the same host is a stub.
  3. Record the stub's name for its target (``_state/aliases.json``, the same
     registry the crawler reads).
  4. Re-fetch each target and re-chunk it with the names prefixed.
  5. Through the embedder Lambda, upsert the target chunks and delete the stub
     chunks (this also patches the vector cache); mirror the same changes in
     the ContentDiff table and the S3 chunk text.

The embedder is invoked synchronously, one batch at a time, so concurrent
patches cannot overwrite each other's vector-cache update.

Dry-run by default; pass --apply to write.

    export AWS_REGION=ap-northeast-1
    uv run python scripts/backfill_redirect_aliases.py            # report only
    uv run python scripts/backfill_redirect_aliases.py --apply
"""

from __future__ import annotations

import asyncio
import json
import random
import sys
from collections import defaultdict
from typing import Any

import boto3
import httpx
from botocore.config import Config

from src.crawler.aliases import AliasRegistry
from src.crawler.handler import _HTML_CONTENT_TYPES, _normalize_url
from src.crawler.parser import ContentChunk, ContentParser
from src.crawler.robots import USER_AGENT
from src.crawler.s3_store import S3ContentStore
from src.crawler.state_store import CrawlStateStore

PREFIX = "au-jibun-bank-dev"
VECTOR_STORE = f"{PREFIX}-vector-store"
CONTENT_DIFF = f"{PREFIX}-content-diff"
EMBEDDER = f"{PREFIX}-embedder"
CONTENT_BUCKET = "au-jibun-bank-dev-crawl-content-568115736711"
#: A stub's only chunk is its title; real single-chunk pages are far longer.
STUB_MAX_CHARS = 200
EMBED_BATCH = 50
SCAN_SEGMENTS = 8
_CFG = Config(retries={"max_attempts": 15, "mode": "adaptive"})


def _scan() -> dict[str, list[tuple[str, int]]]:
    """Return ``{sourceUrl: [(chunkId, text length), ...]}`` for the whole corpus."""
    client = boto3.client("dynamodb", config=_CFG)
    pages: dict[str, list[tuple[str, int]]] = defaultdict(list)
    for segment in range(SCAN_SEGMENTS):
        kwargs: dict[str, Any] = {
            "TableName": VECTOR_STORE,
            "ProjectionExpression": "chunkId, sourceUrl, #t",
            "ExpressionAttributeNames": {"#t": "text"},
            "Segment": segment,
            "TotalSegments": SCAN_SEGMENTS,
        }
        while True:
            resp = client.scan(**kwargs)
            for it in resp.get("Items", []):
                url = it.get("sourceUrl", {}).get("S", "")
                pages[url].append((it["chunkId"]["S"], len(it.get("text", {}).get("S", ""))))
            if "LastEvaluatedKey" not in resp:
                break
            kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
    return pages


async def _get(client: httpx.AsyncClient, url: str) -> bytes | None:
    await asyncio.sleep(random.uniform(1.0, 2.0))  # polite, like the crawler
    try:
        resp = await client.get(url)
        resp.raise_for_status()
    except httpx.HTTPError as exc:
        print(f"  fetch failed {url}: {exc}")
        return None
    ctype = resp.headers.get("content-type", "").lower()
    return resp.content if any(ct in ctype for ct in _HTML_CONTENT_TYPES) else None


async def _collect(
    pages: dict[str, list[tuple[str, int]]], parser: ContentParser, registry: AliasRegistry
) -> tuple[list[str], dict[str, list[ContentChunk]], list[str]]:
    """Return ``(stub chunk ids, {target: chunks}, notes)`` and fill ``registry``."""
    candidates = sorted(
        url for url, chunks in pages.items() if len(chunks) == 1 and chunks[0][1] <= STUB_MAX_CHARS
    )
    print(f"candidate stubs (one short chunk): {len(candidates)}")
    stub_ids: list[str] = []
    targets: set[str] = set()
    notes: list[str] = []
    async with httpx.AsyncClient(
        timeout=30, follow_redirects=True, headers={"User-Agent": USER_AGENT}
    ) as client:
        for url in candidates:
            html = await _get(client, url)
            if html is None:
                continue
            target = parser.refresh_target(html, url)
            if target is None:
                continue
            norm = _normalize_url(target)
            stub_ids.extend(cid for cid, _ in pages[url])
            if httpx.URL(norm).host != httpx.URL(_normalize_url(url)).host:
                notes.append(f"other host, stub only deleted: {url} -> {norm}")
                continue
            registry.record(_normalize_url(url), norm, parser.page_name(html))
            targets.add(norm)
        print(f"redirect stubs: {len(stub_ids)}; targets: {len(targets)}")

        target_chunks: dict[str, list[ContentChunk]] = {}
        for target in sorted(targets):
            html = await _get(client, target)
            if html is None:
                notes.append(f"target not fetched, left for the crawler: {target}")
                continue
            if parser.refresh_target(html, target) is not None:
                notes.append(f"target is itself a stub, left for the crawler: {target}")
                continue
            target_chunks[target] = parser.parse(html, target, registry.names_for(target))
    return stub_ids, target_chunks, notes


def _payload_item(chunk: ContentChunk) -> dict[str, object]:
    return {
        "chunkId": chunk.chunk_id,
        "sourceUrl": chunk.source_url,
        "index": chunk.index,
        "text": chunk.text,
        "contentHash": chunk.content_hash,
        "title": chunk.title,
    }


def _apply(
    stub_ids: list[str],
    target_chunks: dict[str, list[ContentChunk]],
    pages: dict[str, list[tuple[str, int]]],
    registry: AliasRegistry,
) -> None:
    upserts = [c for chunks in target_chunks.values() for c in chunks]
    # A target that now yields fewer chunks would keep stale tail chunks.
    new_ids = {c.chunk_id for c in upserts}
    stale = [
        cid for url in target_chunks for cid, _ in pages.get(url, []) if cid not in new_ids
    ]
    deletes = sorted(set(stub_ids) | set(stale))

    lam = boto3.client("lambda", config=Config(read_timeout=900, retries={"max_attempts": 0}))
    items = [_payload_item(c) for c in upserts]
    starts = list(range(0, max(len(items), 1), EMBED_BATCH))
    for n, start in enumerate(starts):
        payload = {
            "upsert": items[start : start + EMBED_BATCH],
            "delete": deletes if n == 0 else [],
        }
        resp = lam.invoke(
            FunctionName=EMBEDDER,
            InvocationType="RequestResponse",
            Payload=json.dumps(payload).encode("utf-8"),
        )
        body = resp["Payload"].read().decode("utf-8")
        if resp.get("FunctionError"):
            sys.exit(f"embedder failed on batch {n}: {body}")
        print(f"  embedder batch {n + 1}/{len(starts)}: {body}")

    diff = boto3.resource("dynamodb", config=_CFG).Table(CONTENT_DIFF)
    with diff.batch_writer(overwrite_by_pkeys=["chunkId"]) as batch:
        for c in upserts:
            batch.put_item(
                Item={
                    "chunkId": c.chunk_id,
                    "sourceUrl": c.source_url,
                    "contentHash": c.content_hash,
                }
            )
        for cid in deletes:
            batch.delete_item(Key={"chunkId": cid})

    s3 = boto3.client("s3")
    store = S3ContentStore(bucket=CONTENT_BUCKET, client=s3)
    parser = ContentParser()

    async def _store() -> None:
        for c in upserts:
            await store.put(store.build_key(parser.compute_hash(c.source_url), c.chunk_id), c.text)
        for cid in deletes:
            await store.delete(store.build_key(cid.split("#", 1)[0], cid))

    asyncio.run(_store())
    state = CrawlStateStore(bucket=CONTENT_BUCKET, client=s3)
    asyncio.run(state.save_aliases(registry.to_dict()))
    print(f"applied: upserted {len(upserts)}, deleted {len(deletes)}, aliases saved")


def main() -> None:
    apply = "--apply" in sys.argv
    parser = ContentParser()
    state = CrawlStateStore(bucket=CONTENT_BUCKET)
    registry = AliasRegistry(asyncio.run(state.load_aliases()))
    pages = _scan()
    print(f"pages: {len(pages)}, chunks: {sum(len(v) for v in pages.values())}")
    stub_ids, target_chunks, notes = asyncio.run(_collect(pages, parser, registry))
    for note in notes:
        print("  note:", note)
    for target, chunks in sorted(target_chunks.items())[:20]:
        print(f"  {target}: {len(chunks)} chunks, names {registry.names_for(target)}")
    if not apply:
        print("dry run: pass --apply to write")
        return
    _apply(stub_ids, target_chunks, pages, registry)


if __name__ == "__main__":
    main()
