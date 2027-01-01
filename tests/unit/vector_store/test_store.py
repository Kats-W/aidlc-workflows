"""Unit tests for :mod:`src.vector_store.store` (moto DynamoDB)."""

from __future__ import annotations

from decimal import Decimal

import boto3
import numpy as np
import pytest
from moto import mock_aws

from src.crawler.parser import ContentChunk
from src.vector_store.store import VectorStore

TABLE_NAME = "vector-store-test"


@pytest.fixture()
def vector_table():  # type: ignore[no-untyped-def]
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name="ap-northeast-1")
        table = ddb.create_table(
            TableName=TABLE_NAME,
            KeySchema=[{"AttributeName": "chunkId", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "chunkId", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        table.wait_until_exists()
        yield table


def _chunk(cid: str) -> ContentChunk:
    return ContentChunk(
        chunk_id=cid,
        source_url="https://x/faq",
        index=0,
        text=f"text-{cid}",
        content_hash="h",
    )


async def test_upsert_stores_decimal_embedding(vector_table) -> None:  # type: ignore[no-untyped-def]
    store = VectorStore(table=vector_table)
    await store.upsert(_chunk("a#0"), [0.1, 0.2, 0.3])
    item = vector_table.get_item(Key={"chunkId": "a#0"})["Item"]
    assert all(isinstance(v, Decimal) for v in item["embedding"])
    assert item["embedding"] == [Decimal("0.1"), Decimal("0.2"), Decimal("0.3")]
    assert item["text"] == "text-a#0"


async def test_scan_all_returns_floats(vector_table) -> None:  # type: ignore[no-untyped-def]
    store = VectorStore(table=vector_table)
    await store.upsert(_chunk("a#0"), [0.5, 0.5])
    await store.upsert(_chunk("a#1"), [0.1, 0.9])
    items = await store.scan_all()
    assert len(items) == 2
    by_id = {it["chunkId"]: it for it in items}
    assert np.array_equal(by_id["a#0"]["embedding"], [0.5, 0.5])
    assert by_id["a#1"]["embedding"].dtype == np.float32
    assert by_id["a#0"]["sourceUrl"] == "https://x/faq"


async def test_scan_all_embeddings_are_native_floats_not_decimal(  # type: ignore[no-untyped-def]
    vector_table,
) -> None:
    """The read path must avoid ``Decimal`` entirely (memory-pressure fix)."""
    store = VectorStore(table=vector_table)
    await store.upsert(_chunk("a#0"), [0.123, 0.456, 0.789])
    items = await store.scan_all()
    embedding = items[0]["embedding"]
    # A float32 numpy array, not Decimal (and not a Python list of Decimal).
    assert embedding.dtype == np.float32
    assert embedding == pytest.approx([0.123, 0.456, 0.789], abs=1e-6)
    assert not any(isinstance(v, Decimal) for v in embedding.tolist())
    assert type(items[0]["chunkId"]) is str
    assert "text" not in items[0]


async def test_scan_all_paginates_across_pages(vector_table) -> None:  # type: ignore[no-untyped-def]
    """Verify the low-level paginated scan returns every item."""
    store = VectorStore(table=vector_table)
    for i in range(25):
        await store.upsert(_chunk(f"a#{i}"), [float(i), float(i) + 0.5])
    items = await store.scan_all()
    assert len(items) == 25
    assert {it["chunkId"] for it in items} == {f"a#{i}" for i in range(25)}


async def test_scan_all_empty_table_returns_empty(vector_table) -> None:  # type: ignore[no-untyped-def]
    store = VectorStore(table=vector_table)
    assert await store.scan_all() == []


async def test_delete(vector_table) -> None:  # type: ignore[no-untyped-def]
    store = VectorStore(table=vector_table)
    await store.upsert(_chunk("a#0"), [1.0])
    await store.delete("a#0")
    assert "Item" not in vector_table.get_item(Key={"chunkId": "a#0"})


async def test_delete_idempotent(vector_table) -> None:  # type: ignore[no-untyped-def]
    store = VectorStore(table=vector_table)
    await store.delete("missing")  # no raise


async def test_batch_get_texts(vector_table) -> None:  # type: ignore[no-untyped-def]
    store = VectorStore(table=vector_table)
    await store.upsert(_chunk("a#0"), [0.1, 0.2])
    await store.upsert(_chunk("a#1"), [0.3, 0.4])
    texts = await store.batch_get_texts(["a#0", "a#1"])
    assert texts == {
        "a#0": {"text": "text-a#0", "title": ""},
        "a#1": {"text": "text-a#1", "title": ""},
    }


async def test_batch_get_texts_empty(vector_table) -> None:  # type: ignore[no-untyped-def]
    store = VectorStore(table=vector_table)
    assert await store.batch_get_texts([]) == {}


async def test_batch_get_texts_missing_key(vector_table) -> None:  # type: ignore[no-untyped-def]
    store = VectorStore(table=vector_table)
    await store.upsert(_chunk("a#0"), [0.1, 0.2])
    texts = await store.batch_get_texts(["a#0", "missing"])
    assert texts == {"a#0": {"text": "text-a#0", "title": ""}}


async def test_batch_get_texts_splits_requests_at_the_dynamodb_key_limit(
    vector_table,  # type: ignore[no-untyped-def]
) -> None:
    store = VectorStore(table=vector_table)
    ids = [f"p#{i}" for i in range(230)]
    for cid in ids:
        await store.upsert(_chunk(cid), [0.1, 0.2])
    calls: list[int] = []
    real = store._client.batch_get_item

    def spy(**kwargs):  # type: ignore[no-untyped-def]
        calls.append(len(next(iter(kwargs["RequestItems"].values()))["Keys"]))
        return real(**kwargs)

    store._client.batch_get_item = spy  # type: ignore[method-assign]
    texts = await store.batch_get_texts(ids + ids[:5])  # duplicates read once
    assert len(texts) == 230
    assert calls == [100, 100, 30]


async def test_batch_get_texts_retries_unprocessed_keys(
    vector_table, monkeypatch  # type: ignore[no-untyped-def]
) -> None:
    import src.vector_store.store as store_mod

    monkeypatch.setattr(store_mod, "BATCH_GET_RETRY_BASE_S", 0.0)
    store = VectorStore(table=vector_table)
    await store.upsert(_chunk("a#0"), [0.1, 0.2])
    await store.upsert(_chunk("a#1"), [0.3, 0.4])
    real = store._client.batch_get_item
    state = {"n": 0}

    def flaky(**kwargs):  # type: ignore[no-untyped-def]
        state["n"] += 1
        if state["n"] == 1:
            # First call: DynamoDB processes nothing and hands the keys back.
            return {"Responses": {}, "UnprocessedKeys": kwargs["RequestItems"]}
        return real(**kwargs)

    store._client.batch_get_item = flaky  # type: ignore[method-assign]
    texts = await store.batch_get_texts(["a#0", "a#1"])
    assert set(texts) == {"a#0", "a#1"}
    assert state["n"] == 2


async def test_batch_get_texts_gives_up_on_keys_never_processed(
    vector_table, monkeypatch  # type: ignore[no-untyped-def]
) -> None:
    import src.vector_store.store as store_mod

    monkeypatch.setattr(store_mod, "BATCH_GET_RETRY_BASE_S", 0.0)
    store = VectorStore(table=vector_table)
    store._client.batch_get_item = lambda **kw: {  # type: ignore[method-assign,assignment]
        "Responses": {},
        "UnprocessedKeys": kw["RequestItems"],
    }
    assert await store.batch_get_texts(["a#0"]) == {}


async def test_page_version_is_stored_read_and_restamped(vector_table) -> None:  # type: ignore[no-untyped-def]
    store = VectorStore(table=vector_table)
    chunk = ContentChunk(
        chunk_id="p#0", source_url="https://x/", index=0, text="t", content_hash="h",
        page_version="v1", page_chunks=2,
    )
    await store.upsert(chunk, [0.1, 0.2])
    await store.upsert(_chunk("old#0"), [0.1, 0.2])  # stored before versions
    texts = await store.batch_get_texts(["p#0", "old#0"])
    assert texts["p#0"] == {"text": "t", "title": "", "pageVersion": "v1", "pageChunks": "2"}
    assert texts["old#0"] == {"text": "text-old#0", "title": ""}

    assert await store.restamp("p#0", "h", "v2", 3)
    item = vector_table.get_item(Key={"chunkId": "p#0"})["Item"]
    assert (item["pageVersion"], item["pageChunks"], item["text"]) == ("v2", 3, "t")
    assert item["embedding"] == [Decimal("0.1"), Decimal("0.2")]
    # Stored with other text than the new fetch's: the version is not written.
    assert not await store.restamp("p#0", "other", "v3", 3)
    assert vector_table.get_item(Key={"chunkId": "p#0"})["Item"]["pageVersion"] == "v2"


async def test_restamp_makes_no_row_for_a_chunk_not_stored(vector_table) -> None:  # type: ignore[no-untyped-def]
    store = VectorStore(table=vector_table)
    assert not await store.restamp("missing#0", "h", "v1", 1)
    assert "Item" not in vector_table.get_item(Key={"chunkId": "missing#0"})


async def test_a_restamp_timeout_is_a_dynamo_access_error(vector_table) -> None:  # type: ignore[no-untyped-def]
    from unittest.mock import patch

    from botocore.exceptions import ReadTimeoutError

    from src.common.errors import DynamoAccessError

    store = VectorStore(table=vector_table)
    with (
        patch.object(
            vector_table, "update_item", side_effect=ReadTimeoutError(endpoint_url="x")
        ),
        pytest.raises(DynamoAccessError),
    ):
        await store.restamp("p#0", "h", "v", 1)
