"""Unit tests for :mod:`src.crawler.reconcile`."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError

from src.common.errors import DynamoAccessError
from src.crawler.reconcile import UNINDEXED, find_unindexed, forget, mark_unindexed


def _table(pages: list[list[dict[str, Any]]]) -> MagicMock:
    """Segment 0 returns ``pages`` one page per call; the other segments are empty."""

    def scan(**kwargs: Any) -> dict[str, Any]:
        if kwargs["Segment"] != 0:
            return {"Items": []}
        i = kwargs.get("ExclusiveStartKey", {"k": -1})["k"] + 1
        more = {"LastEvaluatedKey": {"k": i}} if i < len(pages) - 1 else {}
        return {"Items": pages[i], **more}

    return MagicMock(scan=MagicMock(side_effect=scan))


def _diff(n: int) -> list[dict[str, Any]]:
    return [{"chunkId": f"h{i}#0", "sourceUrl": f"https://a/{i}/"} for i in range(n)]


async def test_finds_diff_chunks_missing_from_the_vector_store_across_pages() -> None:
    rows = _diff(40)
    diff = _table([rows[:20], rows[20:]])
    vector = _table([[{"chunkId": r["chunkId"]} for r in rows if r["chunkId"] != "h7#0"]])
    assert await find_unindexed(diff, vector) == {"h7#0": "https://a/7/"}
    assert {c.kwargs["TotalSegments"] for c in diff.scan.call_args_list} == {4}


async def test_nothing_missing_returns_empty() -> None:
    rows = _diff(3)
    vector = _table([[{"chunkId": r["chunkId"]} for r in rows]])
    assert await find_unindexed(_table([rows]), vector) == {}


async def test_skips_when_the_vector_store_looks_empty() -> None:
    assert await find_unindexed(_table([_diff(3)]), _table([[]])) is None


async def test_exactly_five_percent_missing_is_still_reconciled() -> None:
    rows = _diff(100)
    vector = _table([[{"chunkId": r["chunkId"]} for r in rows[:95]]])
    assert len(await find_unindexed(_table([rows]), vector) or {}) == 5


async def test_empty_content_diff_returns_empty() -> None:
    assert await find_unindexed(_table([[]]), _table([[]])) == {}


async def test_skips_when_too_many_are_missing() -> None:
    rows = _diff(100)
    vector = _table([[{"chunkId": r["chunkId"]} for r in rows[:90]]])
    assert await find_unindexed(_table([rows]), vector) == {}


async def test_past_the_missing_ratio_the_stale_ones_are_still_returned() -> None:
    rows = [{**r, "pageVersion": "v2"} for r in _diff(100)]
    vector = [{"chunkId": r["chunkId"], "pageVersion": "v1" if i == 0 else "v2"}
              for i, r in enumerate(rows[:90])]
    assert await find_unindexed(_table([rows]), _table([vector])) == {"h0#0": "https://a/0/"}


async def test_scan_failure_raises_dynamo_access_error() -> None:
    bad = MagicMock(scan=MagicMock(side_effect=ClientError({"Error": {"Code": "X"}}, "Scan")))
    with pytest.raises(DynamoAccessError):
        await find_unindexed(bad, _table([[]]))


async def test_forget_deletes_each_row() -> None:
    batch = MagicMock()
    table = MagicMock()
    table.batch_writer.return_value.__enter__.return_value = batch
    await forget(table, ["a#0", "b#1"])
    assert [c.kwargs["Key"] for c in batch.delete_item.call_args_list] == [
        {"chunkId": "a#0"},
        {"chunkId": "b#1"},
    ]


async def test_mark_unindexed_keeps_the_row_with_the_sentinel_hash() -> None:
    batch = MagicMock()
    table = MagicMock()
    table.batch_writer.return_value.__enter__.return_value = batch
    await mark_unindexed(table, {"a#0": "https://a/"})
    batch.put_item.assert_called_once_with(
        Item={"chunkId": "a#0", "sourceUrl": "https://a/", "contentHash": UNINDEXED}
    )


async def test_logs_rows_still_marked_from_an_earlier_run() -> None:
    from unittest.mock import patch

    from src.crawler import reconcile

    rows = [{"chunkId": f"h{i}#0", "sourceUrl": "u", "contentHash": "x"} for i in range(100)]
    rows[3]["contentHash"] = UNINDEXED
    vector = _table([[{"chunkId": r["chunkId"]} for r in rows[5:]]])
    with patch.object(reconcile.logger, "info") as info:
        assert len(await find_unindexed(_table([rows]), vector) or {}) == 5
    assert info.call_args.kwargs["extra"]["already_marked"] == 1


async def test_stored_pages_maps_each_page_hash_to_its_url() -> None:
    from src.crawler.reconcile import stored_pages

    rows = [
        {"chunkId": "h1#0", "sourceUrl": "https://a/1/"},
        {"chunkId": "h1#1", "sourceUrl": "https://a/1/"},
        {"chunkId": "h2#0", "sourceUrl": "https://a/2/"},
    ]
    table = _table([rows[:2], rows[2:]])
    assert await stored_pages(table) == {"h1": "https://a/1/", "h2": "https://a/2/"}
    assert {c.kwargs["ProjectionExpression"] for c in table.scan.call_args_list} == {
        "chunkId, sourceUrl"
    }


async def test_stored_pages_raises_on_a_failed_scan() -> None:
    from src.crawler.reconcile import stored_pages

    error = ClientError({"Error": {"Code": "X", "Message": "m"}}, "Scan")
    with pytest.raises(DynamoAccessError):
        await stored_pages(MagicMock(scan=MagicMock(side_effect=error)))


async def test_a_chunk_left_with_another_page_version_is_sent_again() -> None:
    rows = [{**r, "pageVersion": "v2"} for r in _diff(40)]
    rows[5] = {"chunkId": "h5#0", "sourceUrl": "https://a/5/"}  # row from before versions
    vector = [{"chunkId": r["chunkId"], "pageVersion": "v2"} for r in rows]
    vector[3] = {"chunkId": "h3#0", "pageVersion": "v1"}  # its restamp failed
    vector[4] = {"chunkId": "h4#0"}  # stored before versions, never restamped
    vector[5] = {"chunkId": "h5#0", "pageVersion": "v1"}
    assert await find_unindexed(_table([rows]), _table([vector])) == {
        "h3#0": "https://a/3/",
        "h4#0": "https://a/4/",
    }


async def test_stale_versions_do_not_stop_the_repair() -> None:
    rows = [{**r, "pageVersion": "v2"} for r in _diff(100)]
    # 20% of the chunks kept the old version (a lost batch of restamps), and
    # one is absent: the absent one is still repaired.
    vector = [
        {"chunkId": r["chunkId"], "pageVersion": "v1" if i < 20 else "v2"}
        for i, r in enumerate(rows) if i != 50
    ]
    stale: set[str] = set()
    found = await find_unindexed(_table([rows]), _table([vector]), stale)
    assert found is not None
    assert "h50#0" in found
    assert len(found) == 1 + 20
    assert stale == {f"h{i}#0" for i in range(20)}


async def test_a_marked_chunk_still_stored_stays_to_be_resent() -> None:
    # Marked stale last run (which dropped its version), then its page failed
    # to load: it is sent again, and reported as stored.
    rows = _diff(40)
    rows[2] = {**rows[2], "contentHash": UNINDEXED}
    vector = [{"chunkId": r["chunkId"], "pageVersion": "v1"} for r in rows]
    stale: set[str] = set()
    assert await find_unindexed(_table([rows]), _table([vector]), stale) == {
        "h2#0": "https://a/2/"
    }
    assert stale == {"h2#0"}
