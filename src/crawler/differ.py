"""Differential content detection against the ContentDiff DynamoDB table.

:class:`DifferEngine` compares the freshly crawled chunks against the hashes
persisted from the previous crawl (stored in the ``ContentDiff`` table) and
returns a :class:`DiffResult` describing which chunks were *added*, *changed*,
or *deleted*. :meth:`commit` then reconciles the table to match the new state.
"""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass, field
from typing import Any

from aws_lambda_powertools import Logger
from botocore.exceptions import ClientError

from src.common.errors import DynamoAccessError
from src.crawler.parser import ContentChunk

logger = Logger()


@dataclass(frozen=True, slots=True)
class DiffResult:
    """Outcome of a diff between a fresh crawl and the stored state.

    Attributes:
        added: Chunks present now but not previously stored.
        changed: Chunks whose ``content_hash`` differs from the stored hash.
        deleted: ``chunk_id`` values previously stored but absent from the crawl.
        restamped: Chunks whose text is unchanged but whose page changed
            elsewhere: only their page version needs writing (no embedding).
    """

    added: list[ContentChunk] = field(default_factory=list)
    changed: list[ContentChunk] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    restamped: list[ContentChunk] = field(default_factory=list)

    @property
    def is_empty(self) -> bool:
        """Return True when nothing changed (no embedding work required)."""
        return not (self.added or self.changed or self.deleted or self.restamped)


class DifferEngine:
    """Detects and commits content diffs using the ContentDiff table."""

    def __init__(self, table: Any) -> None:
        """Args:
        table: A boto3 DynamoDB ``Table`` resource for ContentDiff.
        """
        self._table = table

    @staticmethod
    def compute_hash(text: str) -> str:
        """Return the SHA-256 hex digest of ``text`` (UTF-8 encoded)."""
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    async def diff(
        self, new_chunks: list[ContentChunk], crawled_url_hashes: set[str] | None = None
    ) -> DiffResult:
        """Compare ``new_chunks`` to the stored state and classify changes.

        Args:
            new_chunks: Chunks produced by this invocation's crawl.
            crawled_url_hashes: ``{source_url_hash}`` for every page actually
                crawled this invocation. When given, a stored chunk is only
                classified as *deleted* if it belongs to one of these pages
                (i.e. the page was re-crawled and no longer yields that
                chunk). Stored chunks belonging to pages *not* visited this
                invocation (e.g. a partial BFS resumed across invocations)
                are left untouched. When ``None``, every stored chunk absent
                from ``new_chunks`` is treated as deleted (single-pass crawl).
        """
        stored = await self._load_stored()
        seen: set[str] = set()
        added: list[ContentChunk] = []
        changed: list[ContentChunk] = []
        restamped: list[ContentChunk] = []

        for chunk in new_chunks:
            seen.add(chunk.chunk_id)
            prior = stored.get(chunk.chunk_id)
            if prior is None:
                added.append(chunk)
            elif prior[0] != chunk.content_hash:
                changed.append(chunk)
            elif chunk.page_version and prior[1] != chunk.page_version:
                # Same text, but another chunk of the page changed (or the row
                # predates page versions): every chunk must carry the new version.
                restamped.append(chunk)

        stale = stored.keys() - seen
        if crawled_url_hashes is not None:
            stale = {cid for cid in stale if cid.split("#", 1)[0] in crawled_url_hashes}
        deleted = sorted(stale)
        result = DiffResult(added=added, changed=changed, deleted=deleted, restamped=restamped)
        logger.info(
            "diff computed",
            extra={
                "added": len(result.added),
                "changed": len(result.changed),
                "deleted": len(result.deleted),
                "restamped": len(result.restamped),
            },
        )
        return result

    async def commit(self, result: DiffResult) -> None:
        """Reconcile the ContentDiff table to reflect ``result``.

        Added, changed and restamped chunks are upserted (hash, sourceUrl and
        page version); deleted chunk ids are removed.
        """

        def _commit() -> None:
            try:
                with self._table.batch_writer() as batch:
                    for chunk in (*result.added, *result.changed, *result.restamped):
                        item: dict[str, Any] = {
                            "chunkId": chunk.chunk_id,
                            "sourceUrl": chunk.source_url,
                            "contentHash": chunk.content_hash,
                        }
                        if chunk.page_version:
                            item["pageVersion"] = chunk.page_version
                        batch.put_item(Item=item)
                    for chunk_id in result.deleted:
                        batch.delete_item(Key={"chunkId": chunk_id})
            except ClientError as exc:
                raise DynamoAccessError("failed to commit diff to ContentDiff") from exc

        await asyncio.to_thread(_commit)
        logger.info(
            "diff committed",
            extra={
                "upserted": len(result.added) + len(result.changed) + len(result.restamped),
                "deleted": len(result.deleted),
            },
        )

    async def stored_page_hashes(self) -> set[str]:
        """Return the url hash of every page the ContentDiff table holds chunks of."""
        return {chunk_id.split("#", 1)[0] for chunk_id in await self._load_stored()}

    async def _load_stored(self) -> dict[str, tuple[str, str]]:
        """Scan ContentDiff; return ``{chunkId: (contentHash, pageVersion)}``.

        A row written before page versions existed has ``""`` as its version.
        """

        def _scan() -> dict[str, tuple[str, str]]:
            stored: dict[str, tuple[str, str]] = {}
            try:
                kwargs: dict[str, Any] = {
                    "ProjectionExpression": "chunkId, contentHash, pageVersion",
                }
                while True:
                    response = self._table.scan(**kwargs)
                    for item in response.get("Items", []):
                        stored[item["chunkId"]] = (
                            item["contentHash"],
                            item.get("pageVersion", ""),
                        )
                    last_key = response.get("LastEvaluatedKey")
                    if not last_key:
                        break
                    kwargs["ExclusiveStartKey"] = last_key
            except ClientError as exc:
                raise DynamoAccessError("failed to scan ContentDiff") from exc
            return stored

        return await asyncio.to_thread(_scan)
