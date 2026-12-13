#!/usr/bin/env python
"""One-off: delete redirect-stub chunks and index the pages they redirect to.

Before the crawler followed ``<meta http-equiv="refresh">``, every redirect stub
was indexed as one chunk holding nothing but its title (e.g. 「au PAY 連携優遇
プログラム」, which redirects to まとめて金利優遇). Such a chunk ranks high for a
question naming the old page but gives the model nothing to answer from.

This script does once what the fixed crawler now does on every crawl:

  1. Find candidate stubs: pages stored as a single short chunk.
  2. Fetch each one; a page with an immediate meta refresh and no body is a
     stub. Follow chains to the page that holds content.
  3. Through the embedder Lambda, index each such page on an allowed host that
     is not stored yet, and delete the stub chunks (this also patches the
     vector cache); mirror the same changes in the ContentDiff table and the
     S3 chunk text.

The embedder is invoked synchronously, one batch at a time, so concurrent
patches cannot overwrite each other's vector-cache update. Do not run this
while the crawler runs: both patch the vector cache.

Dry-run by default; pass --apply to write.

    export AWS_REGION=ap-northeast-1
    uv run python scripts/backfill_redirect_stubs.py            # report only
    uv run python scripts/backfill_redirect_stubs.py --dump=out.json  # and save findings
    uv run python scripts/backfill_redirect_stubs.py --apply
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

from src.common.errors import ParseError
from src.crawler.handler import _HTML_CONTENT_TYPES, _normalize_url
from src.crawler.parser import ContentChunk, ContentParser
from src.crawler.robots import USER_AGENT
from src.crawler.s3_store import S3ContentStore

PREFIX = "au-jibun-bank-dev"
VECTOR_STORE = f"{PREFIX}-vector-store"
CONTENT_DIFF = f"{PREFIX}-content-diff"
EMBEDDER = f"{PREFIX}-embedder"
CONTENT_BUCKET = "au-jibun-bank-dev-crawl-content-568115736711"
#: Hosts the crawler follows (its seed hosts).
ALLOWED_HOSTS = frozenset({"www.jibunbank.co.jp", "help.jibunbank.co.jp"})
#: A stub's only chunk is its title; real single-chunk pages are far longer.
STUB_MAX_CHARS = 200
EMBED_BATCH = 50
#: Most redirects followed from one stub (guards against loops).
MAX_HOPS = 10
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


def _variants(url: str) -> list[str]:
    """Return the stored keys a page may sit under (old http:// copies too)."""
    https = _normalize_url(url)
    return [https, "http://" + https.removeprefix("https://")]


async def _collect(
    pages: dict[str, list[tuple[str, int]]], parser: ContentParser
) -> tuple[list[str], dict[str, list[ContentChunk]], list[str]]:
    """Return ``(stub chunk ids, {unindexed final page: chunks}, notes)``."""
    candidates = sorted(
        url for url, chunks in pages.items() if len(chunks) == 1 and chunks[0][1] <= STUB_MAX_CHARS
    )
    print(f"candidate stubs (one short chunk): {len(candidates)}")
    stub_ids: set[str] = set()
    notes: list[str] = []
    html_of: dict[str, bytes] = {}
    async with httpx.AsyncClient(
        timeout=30, follow_redirects=True, headers={"User-Agent": USER_AGENT}
    ) as client:

        async def fetch(url: str) -> bytes | None:
            if url not in html_of:
                html = await _get(client, url)
                if html is None:
                    return None
                html_of[url] = html
            return html_of[url]

        # Follow each stub through any chain to the page that holds content.
        finals: set[str] = set()
        for start in candidates:
            url = _normalize_url(start)
            for _ in range(MAX_HOPS):
                html = await fetch(url)
                if html is None:
                    notes.append(f"not fetched, left as is: {url}")
                    break
                target = parser.refresh_target(html, url)
                if target is None:
                    if url != _normalize_url(start):
                        finals.add(url)
                    break
                norm = _normalize_url(target)
                for key in _variants(url):
                    stub_ids.update(cid for cid, _ in pages.get(key, []))
                if httpx.URL(norm).host not in ALLOWED_HOSTS:
                    notes.append(f"other host, stub only deleted: {url} -> {norm}")
                    break
                url = norm
            else:
                notes.append(f"redirect chain too long, stub only deleted: {start}")
        print(f"redirect stub chunks: {len(stub_ids)}; final pages: {len(finals)}")

    # A page already stored is kept current by the routine crawl.
    target_chunks: dict[str, list[ContentChunk]] = {}
    for final in sorted(f for f in finals if not any(v in pages for v in _variants(f))):
        try:
            target_chunks[final] = parser.parse(html_of[final], final)
        except ParseError:
            notes.append(f"final page has no text, stubs only deleted: {final}")
    return sorted(stub_ids), target_chunks, notes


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
) -> None:
    """Write in an order a rerun can recover from.

    Each upsert batch with its ContentDiff and S3 writes first, the deletions
    last: if anything fails midway, the stubs are still stored, so a rerun
    finds them again and redoes the (idempotent) upserts.
    """
    upserts = [c for chunks in target_chunks.values() for c in chunks]
    deletes = list(stub_ids)

    s3 = boto3.client("s3")

    lam = boto3.client("lambda", config=Config(read_timeout=900, retries={"max_attempts": 0}))
    diff = boto3.resource("dynamodb", config=_CFG).Table(CONTENT_DIFF)
    store = S3ContentStore(bucket=CONTENT_BUCKET, client=s3)
    parser = ContentParser()

    def embed(payload: dict[str, object], label: str) -> None:
        resp = lam.invoke(
            FunctionName=EMBEDDER,
            InvocationType="RequestResponse",
            Payload=json.dumps(payload).encode("utf-8"),
        )
        body = resp["Payload"].read().decode("utf-8")
        if resp.get("FunctionError"):
            sys.exit(f"embedder failed on {label}: {body}\nrerun the script to resume")
        print(f"  embedder {label}: {body}")

    async def put_texts(batch: list[ContentChunk]) -> None:
        for c in batch:
            await store.put(store.build_key(parser.compute_hash(c.source_url), c.chunk_id), c.text)

    async def delete_texts(ids: list[str]) -> None:
        for cid in ids:
            await store.delete(store.build_key(cid.split("#", 1)[0], cid))

    starts = list(range(0, len(upserts), EMBED_BATCH))
    for n, start in enumerate(starts):
        batch = upserts[start : start + EMBED_BATCH]
        embed({"upsert": [_payload_item(c) for c in batch], "delete": []}, f"{n + 1}/{len(starts)}")
        with diff.batch_writer(overwrite_by_pkeys=["chunkId"]) as writer:
            for c in batch:
                writer.put_item(
                    Item={
                        "chunkId": c.chunk_id,
                        "sourceUrl": c.source_url,
                        "contentHash": c.content_hash,
                    }
                )
        asyncio.run(put_texts(batch))

    if deletes:
        embed({"upsert": [], "delete": deletes}, "deletes")
        with diff.batch_writer(overwrite_by_pkeys=["chunkId"]) as writer:
            for cid in deletes:
                writer.delete_item(Key={"chunkId": cid})
        asyncio.run(delete_texts(deletes))
    print(f"applied: upserted {len(upserts)}, deleted {len(deletes)}")


def main() -> None:
    apply = "--apply" in sys.argv
    parser = ContentParser()
    pages = _scan()
    print(f"pages: {len(pages)}, chunks: {sum(len(v) for v in pages.values())}")
    stub_ids, target_chunks, notes = asyncio.run(_collect(pages, parser))
    for note in notes:
        print("  note:", note)
    for target, chunks in sorted(target_chunks.items())[:20]:
        print(f"  to index: {target}: {len(chunks)} chunks")
    dump = next((a.split("=", 1)[1] for a in sys.argv if a.startswith("--dump=")), None)
    if dump:
        with open(dump, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "stub_ids": stub_ids,
                    "targets": {
                        t: [_payload_item(c) for c in cs] for t, cs in target_chunks.items()
                    },
                },
                f,
                ensure_ascii=False,
            )
    if not apply:
        print("dry run: pass --apply to write")
        return
    _apply(stub_ids, target_chunks)


if __name__ == "__main__":
    main()
