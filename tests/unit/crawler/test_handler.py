"""Unit tests for :mod:`src.crawler.handler` URL normalization and BFS state."""

from __future__ import annotations

import json
from collections import deque
from unittest.mock import MagicMock, patch

import pytest
from botocore.exceptions import ClientError

from src.common.errors import DynamoAccessError
from src.crawler.differ import DiffResult
from src.crawler.handler import (
    _EMBEDDER_BATCH_SIZE,
    _initial_state,
    _invoke_embedder,
    _load_state,
    _normalize_url,
)
from src.crawler.parser import ContentChunk
from src.crawler.state_store import CrawlStateStore


def test_normalize_strips_fragment() -> None:
    assert _normalize_url("https://www.jibunbank.co.jp/path#section") == (
        "https://www.jibunbank.co.jp/path"
    )


def test_normalize_defaults_empty_path_to_root() -> None:
    assert _normalize_url("https://www.jibunbank.co.jp") == "https://www.jibunbank.co.jp/"


def test_normalize_forces_https_scheme() -> None:
    # http and https of the same page canonicalize to one https URL (no twins).
    assert _normalize_url("http://www.jibunbank.co.jp/pc/x.html") == (
        "https://www.jibunbank.co.jp/pc/x.html"
    )


def test_normalize_strips_query_on_main_site() -> None:
    assert _normalize_url("https://www.jibunbank.co.jp/news/?utm_source=top&page=2") == (
        "https://www.jibunbank.co.jp/news/"
    )


def test_normalize_keeps_id_param_on_faq_host() -> None:
    assert _normalize_url("https://help.jibunbank.co.jp/?id=1234") == (
        "https://help.jibunbank.co.jp/?id=1234"
    )


def test_normalize_drops_non_id_params_on_faq_host() -> None:
    assert _normalize_url("https://help.jibunbank.co.jp/?id=1234&utm_source=search") == (
        "https://help.jibunbank.co.jp/?id=1234"
    )


def test_normalize_drops_query_entirely_when_no_id_on_faq_host() -> None:
    assert _normalize_url("https://help.jibunbank.co.jp/?category=account") == (
        "https://help.jibunbank.co.jp/"
    )


_SEEDS = ["https://www.jibunbank.co.jp/", "https://help.jibunbank.co.jp/"]


def test_initial_state_starts_fresh_when_no_state_persisted() -> None:
    queue, visited = _initial_state(None, _SEEDS)
    assert list(queue) == [_normalize_url(u) for u in _SEEDS]
    assert visited == set()


def test_initial_state_resumes_from_persisted_state() -> None:
    loaded = (deque(["https://www.jibunbank.co.jp/news/"]), {"https://www.jibunbank.co.jp/"})
    queue, visited = _initial_state(loaded, _SEEDS)
    assert queue == loaded[0]
    assert visited == loaded[1]


def test_initial_state_starts_new_cycle_when_persisted_queue_is_empty() -> None:
    loaded = (deque[str](), {"https://www.jibunbank.co.jp/", "https://help.jibunbank.co.jp/"})
    queue, visited = _initial_state(loaded, _SEEDS)
    assert list(queue) == [_normalize_url(u) for u in _SEEDS]
    assert visited == set()


class _DenyingS3Client:
    """Fake S3 client whose ``get_object`` always fails with AccessDenied."""

    def get_object(self, **kwargs: object) -> dict[str, object]:
        raise ClientError({"Error": {"Code": "AccessDenied", "Message": "denied"}}, "GetObject")


async def test_load_state_falls_back_to_fresh_cycle_on_s3_access_error() -> None:
    store = CrawlStateStore(bucket="any-bucket", client=_DenyingS3Client())
    queue, visited = await _load_state(store, _SEEDS)
    assert list(queue) == [_normalize_url(u) for u in _SEEDS]
    assert visited == set()


def test_invoke_embedder_batches_upserts(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setenv("EMBEDDER_FUNCTION_NAME", "embedder-fn")
    added = [
        ContentChunk(
            chunk_id=f"page#{i}",
            source_url="https://x/faq",
            index=i,
            text=f"chunk {i}",
            content_hash=f"h{i}",
        )
        for i in range(_EMBEDDER_BATCH_SIZE + 1)  # spans 2 batches
    ]
    result = DiffResult(added=added, changed=[], deleted=[])

    lambda_client = MagicMock()
    with patch("src.crawler.handler.boto3.client", return_value=lambda_client):
        _invoke_embedder(result)

    assert lambda_client.invoke.call_count == 2
    payloads = [
        json.loads(call.kwargs["Payload"].decode("utf-8"))
        for call in lambda_client.invoke.call_args_list
    ]
    assert len(payloads[0]["upsert"]) == _EMBEDDER_BATCH_SIZE
    assert len(payloads[1]["upsert"]) == 1
    assert "rebuildCache" not in payloads[0]
    assert "rebuildCache" not in payloads[1]


async def test_crawl_url_returns_the_target_of_a_stub_and_stores_nothing() -> None:
    from unittest.mock import AsyncMock

    from src.crawler.handler import _crawl_url
    from src.crawler.parser import ContentParser

    stub = (
        b'<html><head><title>t</title><meta http-equiv="refresh" content="0; url=/t/">'
        b"</head></html>"
    )
    guard = MagicMock(is_allowed=MagicMock(return_value=True))
    store = MagicMock(put=AsyncMock())
    with patch(
        "src.crawler.handler._fetch",
        AsyncMock(return_value=(stub, "text/html", "https://www.jibunbank.co.jp/s/")),
    ):
        chunks, html, target = await _crawl_url(
            MagicMock(), "https://www.jibunbank.co.jp/s/", guard, ContentParser(), store
        )
    assert chunks == [] and html == stub
    assert target == "https://www.jibunbank.co.jp/t/"
    store.put.assert_not_called()


async def test_crawl_url_resolves_a_stub_target_against_the_url_after_http_redirects() -> None:
    from unittest.mock import AsyncMock

    from src.crawler.handler import _crawl_url
    from src.crawler.parser import ContentParser

    stub = b'<html><head><meta http-equiv="refresh" content="0; url=final.html"></head></html>'
    guard = MagicMock(is_allowed=MagicMock(return_value=True))
    moved = "https://www.jibunbank.co.jp/dir/stub.html"
    with patch("src.crawler.handler._fetch", AsyncMock(return_value=(stub, "text/html", moved))):
        _, _, target = await _crawl_url(
            MagicMock(), "https://www.jibunbank.co.jp/old", guard, ContentParser(), MagicMock()
        )
    assert target == "https://www.jibunbank.co.jp/dir/final.html"


def test_prioritize_puts_sitemap_urls_first_and_reads_visited_ones_again() -> None:
    from src.crawler.handler import _prioritize

    base = "https://www.jibunbank.co.jp"
    queue = deque([f"{base}/q1/", f"{base}/new/"])
    visited = {f"{base}/top/", f"{base}/old/"}
    urls = [f"http://{base[8:]}/new/#x", f"{base}/top/", f"{base}/new/"]
    q, v = _prioritize(queue, visited, urls)
    assert list(q) == [f"{base}/new/", f"{base}/top/", f"{base}/q1/"]
    assert v == {f"{base}/old/"}


def _ctx() -> MagicMock:
    return MagicMock(function_name="au-jibun-bank-dev-crawler")


def test_self_continue_does_nothing_without_the_flag_or_when_drained() -> None:
    from src.crawler.handler import _maybe_self_continue

    with patch("src.crawler.handler.boto3.client") as client:
        _maybe_self_continue({}, _ctx(), 10)
        _maybe_self_continue({"autoContinue": True}, _ctx(), 0)
        _maybe_self_continue({"autoContinue": True, "chainsLeft": 0}, _ctx(), 10)
    client.assert_not_called()


def test_self_continue_reinvokes_with_one_chain_less() -> None:
    from src.crawler.handler import _MAX_CHAINS, _maybe_self_continue

    lambda_client = MagicMock()
    with patch("src.crawler.handler.boto3.client", return_value=lambda_client):
        _maybe_self_continue({"autoContinue": True}, _ctx(), 5)
        _maybe_self_continue({"autoContinue": True, "chainsLeft": 3}, _ctx(), 5)
    payloads = [json.loads(c.kwargs["Payload"]) for c in lambda_client.invoke.call_args_list]
    assert payloads == [
        {"autoContinue": True, "chainsLeft": _MAX_CHAINS - 1},
        {"autoContinue": True, "chainsLeft": 2},
    ]
    assert lambda_client.invoke.call_args.kwargs["InvocationType"] == "Event"


def test_self_continue_swallows_a_failed_reinvoke() -> None:
    from src.crawler.handler import _maybe_self_continue

    lambda_client = MagicMock()
    lambda_client.invoke.side_effect = RuntimeError("throttled")
    with patch("src.crawler.handler.boto3.client", return_value=lambda_client):
        _maybe_self_continue({"autoContinue": True}, _ctx(), 5)
    lambda_client.invoke.assert_called_once()


async def _run_handler(
    event: dict, monkeypatch, sitemap_urls: list[str], unindexed: list[str] | None = None
):  # type: ignore[no-untyped-def,type-arg]
    from unittest.mock import AsyncMock

    from src.crawler import handler as h

    base = "https://www.jibunbank.co.jp"
    monkeypatch.setenv("CRAWLER_TARGET_URLS", json.dumps([f"{base}/"]))
    monkeypatch.setenv("CRAWL_CONTENT_BUCKET", "b")
    monkeypatch.setenv("CONTENT_DIFF_TABLE_NAME", "t")
    state = MagicMock(
        load=AsyncMock(return_value=(deque([f"{base}/q/"]), {f"{base}/top/"})),
        save=AsyncMock(),
    )
    seen: list[str] = []

    async def crawl(client, url, guard, parser, store):  # type: ignore[no-untyped-def]
        seen.append(url)
        return [], b"", None

    differ = MagicMock(
        diff=AsyncMock(return_value=MagicMock(is_empty=True, added=[], changed=[], deleted=[])),
        commit=AsyncMock(),
    )
    guard = MagicMock(is_allowed=MagicMock(return_value=True), sitemaps=MagicMock(return_value=[]))
    fetch_sitemaps = AsyncMock(return_value=sitemap_urls)
    unindexed = unindexed or []
    context = MagicMock(get_remaining_time_in_millis=MagicMock(return_value=900_000))
    with (
        patch.object(h, "CrawlStateStore", return_value=state),
        patch.object(h, "S3ContentStore"),
        patch.object(h, "DifferEngine", return_value=differ),
        patch.object(h.boto3, "resource"),
        patch.object(h, "_load_guard", AsyncMock(return_value=guard)),
        patch.object(h, "fetch_sitemap_urls", fetch_sitemaps),
        patch.object(h, "_unindexed_page_urls", AsyncMock(return_value=unindexed)),
        patch.object(h, "_crawl_url", crawl),
        patch.object(h, "_maybe_self_continue"),
        patch.object(h.asyncio, "sleep", AsyncMock()),
    ):
        await h.handler(event, context)
    return seen, fetch_sitemaps, state


async def test_first_invocation_of_a_run_reads_sitemap_urls_first(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    base = "https://www.jibunbank.co.jp"
    seen, fetch_sitemaps, _ = await _run_handler(
        {"autoContinue": True}, monkeypatch, [f"{base}/top/", f"{base}/campaign/new/"]
    )
    assert seen == [f"{base}/top/", f"{base}/campaign/new/", f"{base}/q/"]
    assert fetch_sitemaps.await_args.args[1] == [f"{base}/sitemap.xml"]


async def test_chained_invocation_does_not_read_the_sitemap(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    base = "https://www.jibunbank.co.jp"
    seen, fetch_sitemaps, _ = await _run_handler(
        {"autoContinue": True, "chainsLeft": 5}, monkeypatch, [f"{base}/top/"]
    )
    fetch_sitemaps.assert_not_awaited()
    assert seen == [f"{base}/q/"]


def test_self_continue_stops_on_a_malformed_chains_left() -> None:
    from src.crawler.handler import _maybe_self_continue

    with patch("src.crawler.handler.boto3.client") as client:
        _maybe_self_continue({"autoContinue": True, "chainsLeft": "x"}, _ctx(), 5)
    client.assert_not_called()


async def _sitemaps_chosen(guards_by_host: dict) -> list[str]:  # type: ignore[type-arg]
    from unittest.mock import AsyncMock

    from src.crawler import handler as h

    async def load(url, guards, errors):  # type: ignore[no-untyped-def]
        return guards_by_host.get(h.httpx.URL(url).host)

    fetch = AsyncMock(return_value=[])
    with patch.object(h, "_load_guard", load), patch.object(h, "fetch_sitemap_urls", fetch):
        await h._sitemap_page_urls(
            MagicMock(), ["https://www.jibunbank.co.jp/"], set(guards_by_host), {}, []
        )
    assert fetch.await_args is not None
    return list(fetch.await_args.args[1])


def _guard(sitemaps: list[str], allowed: bool = True) -> MagicMock:
    return MagicMock(
        sitemaps=MagicMock(return_value=sitemaps), is_allowed=MagicMock(return_value=allowed)
    )


async def test_sitemaps_listed_in_robots_are_used() -> None:
    www = "www.jibunbank.co.jp"
    listed = f"https://{www}/sm/index.xml"
    assert await _sitemaps_chosen({www: _guard([listed])}) == [listed]


async def test_fallback_when_robots_lists_only_another_host() -> None:
    www = "www.jibunbank.co.jp"
    chosen = await _sitemaps_chosen({www: _guard(["https://cdn.example/sitemap.xml"])})
    assert chosen == [f"https://{www}/sitemap.xml"]


async def test_sitemap_skipped_when_robots_disallows_it_or_did_not_load() -> None:
    www, help_ = "www.jibunbank.co.jp", "help.jibunbank.co.jp"
    assert await _sitemaps_chosen({www: _guard([], allowed=False), help_: None}) == []


async def test_unindexed_pages_are_read_before_sitemap_pages(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    base = "https://www.jibunbank.co.jp"
    seen, _, _ = await _run_handler(
        {"autoContinue": True}, monkeypatch, [f"{base}/top/"], unindexed=[f"{base}/privacy/"]
    )
    assert seen == [f"{base}/privacy/", f"{base}/top/", f"{base}/q/"]


async def test_chained_invocation_does_not_reconcile(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    base = "https://www.jibunbank.co.jp"
    seen, _, _ = await _run_handler(
        {"autoContinue": True, "chainsLeft": 3}, monkeypatch, [], unindexed=[f"{base}/privacy/"]
    )
    assert seen == [f"{base}/q/"]


async def test_unindexed_rows_are_marked_and_unreachable_ones_forgotten(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from unittest.mock import AsyncMock

    from src.crawler import handler as h

    monkeypatch.setenv("VECTOR_STORE_TABLE_NAME", "v")
    base = "https://www.jibunbank.co.jp"
    missing = {
        "a#0": f"{base}/a/",
        "a#1": f"{base}/a/",
        "h#0": "http://www.jibunbank.co.jp/a/",
        "e#0": "https://evil.example/b/",
        "n#0": "",
    }
    mark, forget = AsyncMock(), AsyncMock()
    with (
        patch.object(h.boto3, "resource"),
        patch.object(h, "find_unindexed", AsyncMock(return_value=missing)),
        patch.object(h, "mark_unindexed", mark),
        patch.object(h, "forget", forget),
    ):
        urls = await h._unindexed_page_urls(MagicMock(), {"www.jibunbank.co.jp"})
    assert urls == [f"{base}/a/"]
    assert mark.await_args is not None and forget.await_args is not None
    assert mark.await_args.args[1] == {"a#0": f"{base}/a/", "a#1": f"{base}/a/"}
    assert forget.await_args.args[1] == ["e#0", "h#0", "n#0"]


@pytest.mark.parametrize(
    "outcome", [DynamoAccessError("x"), RuntimeError("botocore read timeout"), None, {}]
)
async def test_unindexed_page_urls_reads_nothing_on_failure_or_skip(monkeypatch, outcome) -> None:  # type: ignore[no-untyped-def]
    from unittest.mock import AsyncMock

    from src.crawler import handler as h

    monkeypatch.setenv("VECTOR_STORE_TABLE_NAME", "v")
    found = (
        AsyncMock(side_effect=outcome)
        if isinstance(outcome, Exception)
        else AsyncMock(return_value=outcome)
    )
    mark = AsyncMock()
    with (
        patch.object(h.boto3, "resource"),
        patch.object(h, "find_unindexed", found),
        patch.object(h, "mark_unindexed", mark),
    ):
        assert await h._unindexed_page_urls(MagicMock(), {"www.jibunbank.co.jp"}) == []
    mark.assert_not_awaited()


async def test_unindexed_page_urls_survives_a_failed_mark(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from unittest.mock import AsyncMock

    from src.crawler import handler as h

    monkeypatch.setenv("VECTOR_STORE_TABLE_NAME", "v")
    with (
        patch.object(h.boto3, "resource"),
        patch.object(
            h, "find_unindexed", AsyncMock(return_value={"a#0": "https://www.jibunbank.co.jp/a/"})
        ),
        patch.object(h, "mark_unindexed", AsyncMock(side_effect=DynamoAccessError("x"))),
    ):
        assert await h._unindexed_page_urls(MagicMock(), {"www.jibunbank.co.jp"}) == []


async def test_a_marked_chunk_comes_back_as_changed_and_a_dropped_one_as_deleted() -> None:
    from unittest.mock import AsyncMock

    from src.crawler.differ import DifferEngine
    from src.crawler.parser import ContentChunk
    from src.crawler.reconcile import UNINDEXED

    differ = DifferEngine(MagicMock())
    stored = {"p#0": UNINDEXED, "p#1": UNINDEXED}
    chunk = ContentChunk(
        chunk_id="p#0", source_url="https://a/", index=0, text="t", content_hash="real", title=""
    )
    with patch.object(differ, "_load_stored_hashes", AsyncMock(return_value=stored)):
        result = await differ.diff([chunk], {"p"})
    assert [c.chunk_id for c in result.changed] == ["p#0"]
    assert result.deleted == ["p#1"]


async def test_a_failed_forget_still_returns_the_marked_pages(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from unittest.mock import AsyncMock

    from src.crawler import handler as h

    monkeypatch.setenv("VECTOR_STORE_TABLE_NAME", "v")
    base = "https://www.jibunbank.co.jp"
    missing = {"a#0": f"{base}/a/", "h#0": "http://www.jibunbank.co.jp/a/"}
    with (
        patch.object(h.boto3, "resource"),
        patch.object(h, "find_unindexed", AsyncMock(return_value=missing)),
        patch.object(h, "mark_unindexed", AsyncMock()),
        patch.object(h, "forget", AsyncMock(side_effect=DynamoAccessError("x"))),
    ):
        assert await h._unindexed_page_urls(MagicMock(), {"www.jibunbank.co.jp"}) == [f"{base}/a/"]
