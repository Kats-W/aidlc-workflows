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
  3. Through the embedder Lambda, (re-)index each such page on an allowed
     host; mirror it in the ContentDiff table and the S3 chunk text.
  4. Only then delete the stub chunks the same way. A stub is deleted only
     when its chain ends at a page indexed in step 3, at another host, or in
     a loop; if a page of the chain could not be fetched or parsed, or the
     chain is longer than MAX_HOPS, the stub is left for a later run. Chunks
     a re-indexed page no longer has are deleted too.
  5. Rebuild the vector cache from the VectorStore table, so a cache patch
     the embedder could not apply (it only logs that) does not linger. The
     cache is also rebuilt first, as the embedder refuses to patch a drifted one.

Rerunning after a failure is safe: re-indexing is idempotent, and once every
target is indexed the ids to delete are written to the --plan file, so ids
already deleted from the VectorStore (and no longer found by the scan) are
still deleted from the ContentDiff table and S3 on the rerun. Do not run this while the crawler
runs: both change the index.

Dry-run by default; pass --apply with --plan=PATH to write.

    export AWS_REGION=ap-northeast-1
    uv run python scripts/backfill_redirect_stubs.py            # report only
    uv run python scripts/backfill_redirect_stubs.py --dump=out.json  # and save findings
    uv run python scripts/backfill_redirect_stubs.py --apply --plan=plan.json
"""

from __future__ import annotations

import asyncio
import json
import os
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
from src.vector_store.store import VectorStore
from src.vector_store.vector_cache_store import VectorCacheS3Store, build_matrix_and_meta

PREFIX = "au-jibun-bank-dev"
VECTOR_STORE = f"{PREFIX}-vector-store"
CONTENT_DIFF = f"{PREFIX}-content-diff"
EMBEDDER = f"{PREFIX}-embedder"
CONTENT_BUCKET = "au-jibun-bank-dev-crawl-content-568115736711"
#: Hosts the crawler follows (its seed hosts).
ALLOWED_HOSTS = frozenset({"www.jibunbank.co.jp", "help.jibunbank.co.jp"})
#: Candidates to fetch: a stub's stored chunk is its title plus a body of at
#: most 200 characters (the parser's stub limit), so 500 leaves room for the title.
STUB_MAX_CHARS = 500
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


async def _get(client: httpx.AsyncClient, url: str) -> tuple[bytes, str] | None:
    """Return the page and its URL after HTTP redirects, or None if not HTML."""
    await asyncio.sleep(random.uniform(1.0, 2.0))  # polite, like the crawler
    try:
        resp = await client.get(url)
        resp.raise_for_status()
    except httpx.HTTPError as exc:
        print(f"  fetch failed {url}: {exc}")
        return None
    ctype = resp.headers.get("content-type", "").lower()
    if not any(ct in ctype for ct in _HTML_CONTENT_TYPES):
        return None
    return resp.content, str(resp.url)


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
    html_of: dict[str, tuple[bytes, str]] = {}
    async with httpx.AsyncClient(
        timeout=30, follow_redirects=True, headers={"User-Agent": USER_AGENT}
    ) as client:

        async def fetch(url: str) -> tuple[bytes, str] | None:
            if url not in html_of:
                got = await _get(client, url)
                if got is None:
                    return None
                html_of[url] = got
            return html_of[url]

        # Follow each stub through any chain to the page that holds content.
        # chains: final page (or None if the chain needs no indexing) -> stub ids.
        chains: list[tuple[str | None, set[str]]] = []
        for start in candidates:
            url = _normalize_url(start)
            ids: set[str] = set()
            final: str | None = None
            resolved = False
            seen: set[str] = set()
            for _ in range(MAX_HOPS):
                if url in seen:
                    notes.append(f"redirect loop, stub only deleted: {start}")
                    resolved = True
                    break
                seen.add(url)
                got = await fetch(url)
                if got is None:
                    notes.append(f"not fetched, stub left as is: {start} (at {url})")
                    break
                html, base = got
                # Resolve against the URL after any HTTP redirect, as a browser does.
                target = parser.refresh_target(html, base)
                if target is None:
                    if url != _normalize_url(start):
                        final, resolved = url, True
                    break
                for key in _variants(url):
                    ids.update(cid for cid, _ in pages.get(key, []))
                norm = _normalize_url(target)
                if httpx.URL(norm).host not in ALLOWED_HOSTS:
                    notes.append(f"other host, stub only deleted: {url} -> {norm}")
                    resolved = True
                    break
                url = norm
            else:
                notes.append(f"redirect chain too long, stub left as is: {start}")
            if resolved and ids:
                chains.append((final, ids))

    # Index every final page (idempotent, so a partly indexed one is completed);
    # delete a chain's stubs only if its final page is indexed.
    target_chunks: dict[str, list[ContentChunk]] = {}
    unparsable: set[str] = set()
    for final in sorted({f for f, _ in chains if f is not None}):
        try:
            target_chunks[final] = parser.parse(html_of[final][0], final)
        except ParseError:
            unparsable.add(final)
            notes.append(f"final page has no text, its stubs left as is: {final}")
    stub_ids = {cid for final, ids in chains if final not in unparsable for cid in ids}
    print(f"redirect stub chunks to delete: {len(stub_ids)}; pages to index: {len(target_chunks)}")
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


def _write_plan(path: str, stub_ids: list[str]) -> None:
    """Replace the plan file atomically: it may be the only record of some ids."""
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"stub_ids": stub_ids}, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


async def _rebuild_cache(s3: Any) -> int:
    """Write the vector cache afresh from the VectorStore table; return its rows."""
    items = await VectorStore(table_name=VECTOR_STORE).scan_all(consistent=True)
    matrix, meta = build_matrix_and_meta(items)
    await VectorCacheS3Store(bucket=CONTENT_BUCKET, client=s3).write(matrix, meta)
    return len(meta)


def _apply(
    stub_ids: list[str],
    target_chunks: dict[str, list[ContentChunk]],
    pages: dict[str, list[tuple[str, int]]],
    plan: str,
) -> None:
    """Index the targets, delete the stubs, then rebuild the vector cache (see the module doc)."""
    upserts = [c for chunks in target_chunks.values() for c in chunks]
    new_ids = {c.chunk_id for c in upserts}
    # Chunks a re-indexed page no longer has (it got shorter, or an http:// copy).
    stale = {
        cid
        for url in target_chunks
        for key in _variants(url)
        for cid, _ in pages.get(key, [])
        if cid not in new_ids
    }
    earlier: list[str] = []
    if os.path.exists(plan):
        with open(plan, encoding="utf-8") as f:
            earlier = json.load(f)["stub_ids"]
        print(f"plan {plan}: {len(earlier)} ids from an earlier run")

    s3 = boto3.client("s3")
    # Start from a consistent cache: the embedder refuses to patch a drifted one
    # (its matrix and meta rows differ), which would stop every run here.
    print(f"vector cache rebuilt before writing: {asyncio.run(_rebuild_cache(s3))} chunks")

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

    # Written only now, after every target is indexed: the ids in the plan are
    # safe to delete on any later run, even if their targets fail to fetch then.
    # Never delete what this run just indexed (an earlier plan may list it as stale).
    deletes = sorted((set(stub_ids) | stale | set(earlier)) - new_ids)
    _write_plan(plan, deletes)

    if deletes:
        embed({"upsert": [], "delete": deletes}, "deletes")
        with diff.batch_writer(overwrite_by_pkeys=["chunkId"]) as writer:
            for cid in deletes:
                writer.delete_item(Key={"chunkId": cid})
        asyncio.run(delete_texts(deletes))
    print(f"applied: upserted {len(upserts)}, deleted {len(deletes)}")

    print(f"vector cache rebuilt: {asyncio.run(_rebuild_cache(s3))} chunks")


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
        print("dry run: pass --apply --plan=PATH to write")
        return
    plan = next((a.split("=", 1)[1] for a in sys.argv if a.startswith("--plan=")), None)
    if not plan:
        sys.exit("--apply needs --plan=PATH: it keeps the ids to delete so a rerun can finish them")
    _apply(stub_ids, target_chunks, pages, plan)


if __name__ == "__main__":
    main()
