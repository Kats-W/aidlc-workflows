"""Unit tests for :mod:`src.crawler.handler` URL normalization and BFS state."""

from __future__ import annotations

import json
from collections import deque
from unittest.mock import ANY, MagicMock, patch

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


async def test_crawl_url_does_not_index_a_url_that_http_redirects_elsewhere() -> None:
    from unittest.mock import AsyncMock

    from src.crawler.handler import _crawl_url
    from src.crawler.parser import ContentParser

    page = b"<html><head><title>t</title></head><body><p>body</p></body></html>"
    guard = MagicMock(is_allowed=MagicMock(return_value=True))
    store = MagicMock(put=AsyncMock())
    moved = "https://www.jibunbank.co.jp/dir/page.html"
    with patch("src.crawler.handler._fetch", AsyncMock(return_value=(page, "text/html", moved))):
        chunks, html, target = await _crawl_url(
            MagicMock(), "https://www.jibunbank.co.jp/old", guard, ContentParser(), store
        )
    assert (chunks, html, target) == ([], b"", moved)
    store.put.assert_not_called()


async def test_crawl_url_treats_a_redirect_to_the_same_normalized_url_as_no_redirect() -> None:
    from unittest.mock import AsyncMock

    from src.crawler.handler import _crawl_url
    from src.crawler.parser import ContentParser

    stub = b'<html><head><meta http-equiv="refresh" content="0; url=final.html"></head></html>'
    guard = MagicMock(is_allowed=MagicMock(return_value=True))
    url = "https://www.jibunbank.co.jp/dir/stub.html"
    with patch(
        "src.crawler.handler._fetch", AsyncMock(return_value=(stub, "text/html", url + "#top"))
    ):
        _, html, target = await _crawl_url(MagicMock(), url, guard, ContentParser(), MagicMock())
    assert html == stub
    assert target == "https://www.jibunbank.co.jp/dir/final.html"


@pytest.mark.parametrize(
    ("url", "final"),
    [
        (
            "https://www.jibunbank.co.jp/news/手数料.html",
            "https://www.jibunbank.co.jp/news/%E6%89%8B%E6%95%B0%E6%96%99.html",
        ),
        ("https://www.jibunbank.co.jp/a/", "https://WWW.jibunbank.co.jp:443/a/"),
    ],
)
async def test_crawl_url_does_not_take_an_encoded_url_for_a_redirect(url: str, final: str) -> None:
    from unittest.mock import AsyncMock

    from src.crawler.handler import _crawl_url
    from src.crawler.parser import ContentParser

    page = b"<html><head><title>t</title></head><body><p>body</p></body></html>"
    guard = MagicMock(is_allowed=MagicMock(return_value=True))
    store = MagicMock(put=AsyncMock(), build_key=MagicMock(return_value="k"))
    with patch("src.crawler.handler._fetch", AsyncMock(return_value=(page, "text/html", final))):
        chunks, _, target = await _crawl_url(MagicMock(), url, guard, ContentParser(), store)
    assert chunks and target is None


async def test_crawl_url_does_not_count_a_redirected_pdf_as_a_moved_page() -> None:
    from unittest.mock import AsyncMock

    from src.crawler.handler import _crawl_url
    from src.crawler.parser import ContentParser

    guard = MagicMock(is_allowed=MagicMock(return_value=True))
    final = "https://www.jibunbank.co.jp/pdf/b.pdf"
    with patch(
        "src.crawler.handler._fetch", AsyncMock(return_value=(b"%PDF", "application/pdf", final))
    ):
        result = await _crawl_url(
            MagicMock(),
            "https://www.jibunbank.co.jp/pdf/a.pdf",
            guard,
            ContentParser(),
            MagicMock(),
        )
    assert result == ([], b"", None)


async def test_crawl_url_reads_an_old_announcement_but_does_not_index_it() -> None:
    from unittest.mock import AsyncMock

    from src.crawler.handler import _crawl_url
    from src.crawler.parser import ContentParser

    page = (
        "<html><head><title>システムメンテナンスのお知らせ</title></head>"
        "<body><p>2019年4月1日 メンテナンスを行います。</p></body></html>"
    ).encode()
    url = "https://www.jibunbank.co.jp/announcement/important/detail/abc/index.html"
    guard = MagicMock(is_allowed=MagicMock(return_value=True))
    store = MagicMock(put=AsyncMock())
    with patch("src.crawler.handler._fetch", AsyncMock(return_value=(page, "text/html", url))):
        chunks, html, target = await _crawl_url(MagicMock(), url, guard, ContentParser(), store)
    assert (chunks, html, target) == ([], page, None)
    store.put.assert_not_called()


@pytest.mark.parametrize(
    ("status", "error"),
    [(404, "PageGoneError"), (410, "PageGoneError"), (503, "FetchTimeoutError")],
)
async def test_fetch_tells_a_missing_page_from_a_failed_fetch(status: int, error: str) -> None:
    import httpx

    from src.common import errors
    from src.crawler.handler import _fetch

    transport = httpx.MockTransport(lambda request: httpx.Response(status))
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(getattr(errors, error)):
            await _fetch(client, "https://www.jibunbank.co.jp/x/")


def test_invoke_embedder_spreads_deletes_over_batches(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from src.crawler.handler import _EMBEDDER_DELETE_BATCH_SIZE

    monkeypatch.setenv("EMBEDDER_FUNCTION_NAME", "embedder-fn")
    deleted = [f"h{i}#0" for i in range(_EMBEDDER_DELETE_BATCH_SIZE * 2 + 1)]
    added = [
        ContentChunk(chunk_id="p#0", source_url="https://x/", index=0, text="t", content_hash="h")
    ]
    lambda_client = MagicMock()
    with patch("src.crawler.handler.boto3.client", return_value=lambda_client):
        _invoke_embedder(DiffResult(added=added, changed=[], deleted=deleted))
    payloads = [
        json.loads(call.kwargs["Payload"].decode("utf-8"))
        for call in lambda_client.invoke.call_args_list
    ]
    assert [len(p["delete"]) for p in payloads] == [_EMBEDDER_DELETE_BATCH_SIZE] * 2 + [1]
    assert [len(p["upsert"]) for p in payloads] == [1, 0, 0]
    assert [d for p in payloads for d in p["delete"]] == deleted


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
    event: dict,
    monkeypatch,
    sitemap_urls: list[str],
    unindexed: list[str] | None = None,
    queue: list[str] | None = None,
    crawl_fn=None,
    out_of_scope: set[str] | None = None,
    recheck: list[str] | None = None,
    faq: list[str] | None = None,
    stored: set[str] | Exception | None = None,
    visited: set[str] | None = None,
    link_log=None,  # type: ignore[no-untyped-def]
    remaining_ms: list[int] | None = None,
    on_state_save=None,  # type: ignore[no-untyped-def]
):  # type: ignore[no-untyped-def,type-arg]
    from unittest.mock import AsyncMock

    from src.crawler import handler as h

    base = "https://www.jibunbank.co.jp"
    monkeypatch.setenv("CRAWLER_TARGET_URLS", json.dumps([f"{base}/"]))
    monkeypatch.setenv("CRAWL_CONTENT_BUCKET", "b")
    monkeypatch.setenv("CONTENT_DIFF_TABLE_NAME", "t")
    state = MagicMock(
        load=AsyncMock(
            return_value=(
                deque(queue or [f"{base}/q/"]),
                {f"{base}/top/"} if visited is None else visited,
            )
        ),
        save=AsyncMock(side_effect=on_state_save),
    )
    seen: list[str] = []

    async def crawl(client, url, guard, parser, store):  # type: ignore[no-untyped-def]
        seen.append(url)
        if crawl_fn is not None:
            return await crawl_fn(url)
        return [], b"", None

    differ = MagicMock(
        diff=AsyncMock(return_value=MagicMock(is_empty=True, added=[], changed=[], deleted=[])),
        commit=AsyncMock(),
        stored_page_hashes=AsyncMock(
            side_effect=stored if isinstance(stored, Exception) else None,
            return_value=stored or set(),
        ),
    )
    guard = MagicMock(is_allowed=MagicMock(return_value=True), sitemaps=MagicMock(return_value=[]))
    fetch_sitemaps = AsyncMock(return_value=sitemap_urls)
    unindexed = unindexed or []
    context = MagicMock(
        get_remaining_time_in_millis=MagicMock(side_effect=remaining_ms, return_value=900_000)
        if remaining_ms
        else MagicMock(return_value=900_000)
    )
    from src.crawler.faq_links import FaqLinkLog

    link_store = MagicMock(load=AsyncMock(return_value=link_log or FaqLinkLog()), save=AsyncMock())
    report = MagicMock(return_value=True)
    with (
        patch.object(h, "FaqLinkLogStore", return_value=link_store),
        patch.object(h, "send_report", report),
        patch.object(h, "CrawlStateStore", return_value=state),
        patch.object(h, "S3ContentStore"),
        patch.object(h, "DifferEngine", return_value=differ),
        patch.object(h.boto3, "resource"),
        patch.object(h, "_load_guard", AsyncMock(return_value=guard)),
        patch.object(h, "fetch_sitemap_urls", fetch_sitemaps),
        patch.object(h, "_unindexed_page_urls", AsyncMock(return_value=unindexed)),
        patch.object(
            h, "_out_of_scope_pages", AsyncMock(return_value=(out_of_scope or set(), recheck or []))
        ),
        patch.object(h, "_faq_sweep_urls", AsyncMock(return_value=faq or [])),
        patch.object(h, "_crawl_url", crawl),
        patch.object(h, "_maybe_self_continue"),
        patch.object(h.asyncio, "sleep", AsyncMock()),
    ):
        await h.handler(event, context)
    _run_handler.differ = differ  # type: ignore[attr-defined]
    _run_handler.link_store = link_store  # type: ignore[attr-defined]
    _run_handler.report = report  # type: ignore[attr-defined]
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
    stored = {"p#0": (UNINDEXED, ""), "p#1": (UNINDEXED, "")}
    chunk = ContentChunk(
        chunk_id="p#0", source_url="https://a/", index=0, text="t", content_hash="real", title=""
    )
    with patch.object(differ, "_load_stored", AsyncMock(return_value=stored)):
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


def _hash(url: str) -> str:
    from src.crawler.parser import ContentParser

    return ContentParser().compute_hash(url)


def _deleted_pages() -> set[str]:
    return _run_handler.differ.diff.await_args.args[1]  # type: ignore[attr-defined,no-any-return]


async def test_out_of_scope_urls_are_neither_queued_nor_read(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    base = "https://www.jibunbank.co.jp"

    async def crawl(url):  # type: ignore[no-untyped-def]
        html = f'<a href="{base}/column/a/">c</a><a href="{base}/new/">n</a>'.encode()
        return [], html, None

    seen, _, _ = await _run_handler(
        {"autoContinue": True},
        monkeypatch,
        [f"{base}/pc/x/", f"{base}/ces/a/"],
        queue=[f"{base}/q/", f"{base}/redirect/r/"],
        crawl_fn=crawl,
        out_of_scope={"stale"},
    )
    assert seen == [f"{base}/q/", f"{base}/new/"]
    assert "stale" in _deleted_pages()


async def test_gone_and_redirected_pages_are_deleted_and_the_target_read(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from src.common.errors import PageGoneError

    base = "https://www.jibunbank.co.jp"

    async def crawl(url):  # type: ignore[no-untyped-def]
        if url == f"{base}/gone/":
            raise PageGoneError("404")
        if url == f"{base}/moved":
            return [], b"", f"{base}/moved/"
        return [], b"<p>x</p>", None

    seen, _, _ = await _run_handler(
        {"autoContinue": True, "chainsLeft": 3},
        monkeypatch,
        [],
        queue=[f"{base}/gone/", f"{base}/moved"],
        crawl_fn=crawl,
    )
    assert seen == [f"{base}/gone/", f"{base}/moved", f"{base}/moved/"]
    assert {_hash(f"{base}/gone/"), _hash(f"{base}/moved")} <= _deleted_pages()


async def test_nothing_vanished_is_deleted_when_too_many_pages_vanish(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from src.common.errors import PageGoneError

    base = "https://www.jibunbank.co.jp"
    urls = [f"{base}/p{i}/" for i in range(30)]

    async def crawl(url):  # type: ignore[no-untyped-def]
        if int(url.rstrip("/").rsplit("p", 1)[1]) < 25:
            raise PageGoneError("404")
        return [], b"<p>x</p>", None

    await _run_handler(
        {"autoContinue": True, "chainsLeft": 3}, monkeypatch, [], queue=urls, crawl_fn=crawl
    )
    assert _deleted_pages() == {_hash(u) for u in urls[25:]}


async def test_out_of_scope_pages_lists_stored_pages_no_crawl_keeps() -> None:
    from unittest.mock import AsyncMock

    from src.crawler import handler as h

    stored = {
        "a": "https://www.jibunbank.co.jp/column/x/",
        "b": "http://www.jibunbank.co.jp/loan/",
        "c": "https://www.jibunbank.co.jp/loan/",
        "d": "https://help.jibunbank.co.jp/faq_detail.html?id=1&x=2",
        "e": "https://help.jibunbank.co.jp/faq_detail.html?id=1284",
        "f": "",
    }
    stored["g"] = "https://www.jibunbank.co.jp/campaign/2019/20190101_x/"
    stored["h"] = "https://www.jibunbank.co.jp/announcement/2019/a.html"
    stored["i"] = "http://www.jibunbank.co.jp/campaign/2019/20190101_x/"
    with patch.object(h, "stored_pages", AsyncMock(return_value=stored)):
        assert await h._out_of_scope_pages(MagicMock()) == (
            {"a", "b", "d", "i"},
            [stored["h"], stored["g"]],
        )
    with patch.object(h, "stored_pages", AsyncMock(side_effect=DynamoAccessError("x"))):
        assert await h._out_of_scope_pages(MagicMock()) == (set(), [])


@pytest.mark.parametrize(
    ("gone", "total", "deleted"), [(20, 30, True), (21, 200, True), (21, 100, False)]
)
async def test_vanished_pages_are_deleted_up_to_the_outage_threshold(
    monkeypatch, gone: int, total: int, deleted: bool
) -> None:  # type: ignore[no-untyped-def]
    from src.common.errors import PageGoneError

    base = "https://www.jibunbank.co.jp"
    urls = [f"{base}/p{i}/" for i in range(total)]
    gone_urls = set(urls[:gone])

    async def crawl(url):  # type: ignore[no-untyped-def]
        if url in gone_urls:
            raise PageGoneError("404")
        return [], b"<p>x</p>", None

    await _run_handler(
        {"autoContinue": True, "chainsLeft": 3},
        monkeypatch,
        [],
        queue=urls,
        crawl_fn=crawl,
        out_of_scope={"stale"},
    )
    pages = _deleted_pages()
    assert ({_hash(u) for u in gone_urls} <= pages) is deleted
    assert {_hash(u) for u in urls[gone:]} <= pages


async def test_a_meta_refresh_stub_is_not_counted_as_vanished(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from src.common.errors import PageGoneError

    base = "https://www.jibunbank.co.jp"
    urls = [f"{base}/s{i}/" for i in range(30)]

    async def crawl(url):  # type: ignore[no-untyped-def]
        if url.startswith(f"{base}/s"):
            return [], b"<meta http-equiv=refresh>", f"{base}/t/"
        raise PageGoneError("404")

    await _run_handler(
        {"autoContinue": True, "chainsLeft": 3}, monkeypatch, [], queue=urls, crawl_fn=crawl
    )
    assert {_hash(u) for u in urls} <= _deleted_pages()


async def test_stored_dated_pages_are_read_again_after_the_sitemap(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    base = "https://www.jibunbank.co.jp"
    seen, _, _ = await _run_handler(
        {"autoContinue": True},
        monkeypatch,
        [f"{base}/top/"],
        recheck=[f"{base}/campaign/2019/20190101_x/"],
    )
    assert seen == [f"{base}/top/", f"{base}/campaign/2019/20190101_x/", f"{base}/q/"]


async def test_crawl_url_judges_a_campaign_by_a_date_past_the_first_chunk() -> None:
    import datetime
    from unittest.mock import AsyncMock

    from src.crawler.handler import _crawl_url
    from src.crawler.parser import ContentParser

    filler = "特典の詳細です。" * 400
    page = (
        "<html><head><title>c</title></head><body>"
        f"<p>2024年10月開始 {filler}</p><p>期間は2027年12月31日まで</p></body></html>"
    ).encode()
    url = "https://www.jibunbank.co.jp/campaign/2024/20241015_x/"
    guard = MagicMock(is_allowed=MagicMock(return_value=True))
    store = MagicMock(put=AsyncMock(), build_key=MagicMock(return_value="k"))
    with (
        patch("src.crawler.handler._fetch", AsyncMock(return_value=(page, "text/html", url))),
        patch("src.crawler.scope._today", return_value=datetime.date(2026, 12, 17)),
    ):
        chunks, _, _ = await _crawl_url(MagicMock(), url, guard, ContentParser(), store)
    assert len(chunks) > 1 and "2027年12月" not in chunks[0].text


_FAQ = "https://help.jibunbank.co.jp/faq_detail.html?id="


async def test_faq_ids_are_read_after_the_stored_dated_pages(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    base = "https://www.jibunbank.co.jp"
    seen, _, _ = await _run_handler(
        {"autoContinue": True},
        monkeypatch,
        [f"{base}/top/"],
        recheck=[f"{base}/campaign/2019/20190101_x/"],
        faq=[f"{_FAQ}1", f"{_FAQ}2"],
        visited=set(),
    )
    assert seen == [
        f"{base}/top/",
        f"{base}/campaign/2019/20190101_x/",
        f"{_FAQ}1",
        f"{_FAQ}2",
        f"{base}/q/",
    ]


async def test_faq_ids_are_not_swept_by_a_continuing_invocation(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    seen, _, _ = await _run_handler(
        {"autoContinue": True, "chainsLeft": 3}, monkeypatch, [], faq=[f"{_FAQ}1"]
    )
    assert f"{_FAQ}1" not in seen


async def test_faq_sweep_covers_every_id_past_the_highest_stored() -> None:
    from unittest.mock import AsyncMock

    from src.crawler import handler as h

    stored = {
        "a": f"{_FAQ}5",
        "b": f"{_FAQ}12",
        "c": "https://help.jibunbank.co.jp/faq_detail.html",
        "d": f"{_FAQ}99x",
        "e": "https://www.jibunbank.co.jp/faq_detail.html?id=500",
        "f": "",
    }
    hosts = {"www.jibunbank.co.jp", "help.jibunbank.co.jp"}
    with (
        patch.object(h, "stored_pages", AsyncMock(return_value=stored)),
        patch.object(h, "_FAQ_ID_MARGIN", 3),
    ):
        urls = await h._faq_sweep_urls(MagicMock(), hosts)
        assert urls == [f"{_FAQ}{i}" for i in range(1, 16)]
        assert all(h._normalize_url(u) == u for u in urls)
        assert await h._faq_sweep_urls(MagicMock(), {"www.jibunbank.co.jp"}) == []
    with patch.object(
        h, "stored_pages", AsyncMock(return_value={"a": "https://www.jibunbank.co.jp/"})
    ):
        assert await h._faq_sweep_urls(MagicMock(), hosts) == []
    with patch.object(h, "stored_pages", AsyncMock(side_effect=DynamoAccessError("x"))):
        assert await h._faq_sweep_urls(MagicMock(), hosts) == []


_NOT_FOUND_PAGE = (
    "<html><head><title></title></head><body><p>ホーム 内容参照</p>"
    "<p>ご指定のFAQは削除されたか見つかりません。</p></body></html>"
).encode()


@pytest.mark.parametrize(
    ("url", "missing"),
    [(f"{_FAQ}999999", True), ("https://www.jibunbank.co.jp/news/", False)],
)
async def test_crawl_url_reports_an_faq_id_with_no_article(url: str, missing: bool) -> None:
    from unittest.mock import AsyncMock

    from src.crawler import handler as h
    from src.crawler.parser import ContentParser

    guard = MagicMock(is_allowed=MagicMock(return_value=True))
    store = MagicMock(put=AsyncMock(), build_key=MagicMock(return_value="k"))
    fetched = AsyncMock(return_value=(_NOT_FOUND_PAGE, "text/html", url))
    with patch.object(h, "_fetch", fetched):
        if missing:
            with pytest.raises(h._FaqNotFoundError):
                await h._crawl_url(MagicMock(), url, guard, ContentParser(), store)
            store.put.assert_not_called()
        else:
            chunks, _, _ = await h._crawl_url(MagicMock(), url, guard, ContentParser(), store)
            assert chunks


async def test_only_stored_faq_ids_with_no_article_are_deleted(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from src.common.errors import PageGoneError
    from src.crawler import handler as h

    base = "https://www.jibunbank.co.jp"
    missing = [f"{_FAQ}{i}" for i in range(100)]
    urls = [*missing, f"{base}/gone/", f"{base}/ok/"]

    async def crawl(url):  # type: ignore[no-untyped-def]
        if url.startswith(_FAQ):
            raise h._FaqNotFoundError(url)
        if url.endswith("/gone/"):
            raise PageGoneError("404")
        return [], b"<p>x</p>", None

    await _run_handler(
        {"autoContinue": True, "chainsLeft": 3},
        monkeypatch,
        [],
        queue=urls,
        crawl_fn=crawl,
        stored={_hash(missing[7]), _hash(f"{base}/ok/")},
    )
    # 100 ids with no article, one stored: only that one counts against the
    # outage threshold, so the 404 page is deleted too.
    assert _deleted_pages() == {_hash(missing[7]), _hash(f"{base}/gone/"), _hash(f"{base}/ok/")}


async def test_faq_ids_with_no_article_are_kept_when_stored_pages_cannot_be_read(
    monkeypatch,
) -> None:  # type: ignore[no-untyped-def]
    from src.crawler import handler as h

    async def crawl(url):  # type: ignore[no-untyped-def]
        raise h._FaqNotFoundError(url)

    await _run_handler(
        {"autoContinue": True, "chainsLeft": 3},
        monkeypatch,
        [],
        queue=[f"{_FAQ}1"],
        crawl_fn=crawl,
        stored=DynamoAccessError("x"),
    )
    assert _deleted_pages() == set()


async def test_too_many_stored_faq_ids_with_no_article_delete_nothing(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from src.crawler import handler as h

    missing = [f"{_FAQ}{i}" for i in range(30)]

    async def crawl(url):  # type: ignore[no-untyped-def]
        raise h._FaqNotFoundError(url)

    await _run_handler(
        {"autoContinue": True, "chainsLeft": 3},
        monkeypatch,
        [],
        queue=missing,
        crawl_fn=crawl,
        stored={_hash(u) for u in missing},
    )
    assert _deleted_pages() == set()


async def test_faq_ids_are_not_swept_when_the_previous_cycle_is_unfinished(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    seen, _, _ = await _run_handler({"autoContinue": True}, monkeypatch, [], faq=[f"{_FAQ}1"])
    assert f"{_FAQ}1" not in seen


async def test_stored_faq_ids_with_no_article_in_a_window_of_empty_ids_delete_nothing(
    monkeypatch,
) -> None:  # type: ignore[no-untyped-def]
    """The help site shows the notice for every id: stored ones are few among them."""
    from src.crawler import handler as h

    missing = [f"{_FAQ}{i}" for i in range(300)]
    stored = {_hash(u) for u in missing[::7]}  # 43 stored, 257 never stored
    ok = [f"https://www.jibunbank.co.jp/p{i}/" for i in range(10)]

    async def crawl(url):  # type: ignore[no-untyped-def]
        if url.startswith(_FAQ):
            raise h._FaqNotFoundError(url)
        return [], b"<p>x</p>", None

    await _run_handler(
        {"autoContinue": True, "chainsLeft": 3},
        monkeypatch,
        [],
        queue=[*missing, *ok],
        crawl_fn=crawl,
        stored=stored,
    )
    assert _deleted_pages() == {_hash(u) for u in ok}


async def test_faq_sweep_stops_at_the_ceiling() -> None:
    from unittest.mock import AsyncMock

    from src.crawler import handler as h

    hosts = {"help.jibunbank.co.jp"}
    with (
        patch.object(h, "stored_pages", AsyncMock(return_value={"a": f"{_FAQ}100000"})),
        patch.object(h, "_FAQ_ID_CEILING", 50),
    ):
        assert await h._faq_sweep_urls(MagicMock(), hosts) == [f"{_FAQ}{i}" for i in range(1, 51)]


def _fixture(name: str) -> bytes:
    from pathlib import Path

    return (Path(__file__).parent / "fixtures" / name).read_bytes()


@pytest.mark.parametrize(
    ("name", "url", "missing"),
    [
        ("faq_not_found.html", f"{_FAQ}999999", True),
        ("faq_not_found.html", "https://www.help.jibunbank.co.jp/faq_detail.html?id=1", True),
        ("faq_article.html", f"{_FAQ}576", False),
        ("faq_not_found.html", "https://www.jibunbank.co.jp/faq_detail.html?id=1", False),
    ],
)
def test_a_live_faq_page_with_no_article_is_told_from_a_real_article(
    name: str, url: str, missing: bool
) -> None:
    """Pages captured from help.jibunbank.co.jp on 2026-12-18."""
    from src.crawler import handler as h
    from src.crawler.parser import ContentParser

    chunks = ContentParser().parse(_fixture(name), url)
    text = "".join(c.text for c in chunks)
    assert h._is_missing_faq(url, text) is missing


@pytest.mark.parametrize(
    ("url", "text", "missing"),
    [
        (f"{_FAQ}1", "ご指定のFAQは\n削除されたか 見つかりません", True),
        (f"{_FAQ}1", "本文", False),
        ("https://www.jibunbank.co.jp/x/", "ご指定のFAQは削除されたか見つかりません", False),
    ],
)
def test_missing_faq_is_told_by_the_notice_alone(url: str, text: str, missing: bool) -> None:
    from src.crawler import handler as h

    assert h._is_missing_faq(url, text) is missing


async def test_an_faq_page_whose_title_cannot_be_read_is_still_indexed() -> None:
    from unittest.mock import AsyncMock

    from src.crawler import handler as h
    from src.crawler.parser import ContentParser

    url = f"{_FAQ}576"
    page = b"<html><head><title></title></head><body><p>FAQ answer</p></body></html>"
    guard = MagicMock(is_allowed=MagicMock(return_value=True))
    store = MagicMock(put=AsyncMock(), build_key=MagicMock(return_value="k"))
    with patch.object(h, "_fetch", AsyncMock(return_value=(page, "text/html", url))):
        chunks, _, _ = await h._crawl_url(MagicMock(), url, guard, ContentParser(), store)
    assert chunks


async def test_dead_faq_links_are_reported_when_the_cycle_ends(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from src.crawler import handler as h

    base = "https://www.jibunbank.co.jp"
    page = (
        f'<a href="{_FAQ}7&category=2143&page=1">Welcome期間</a>'
        f'<a href="{_FAQ}8">ok</a><a href="{base}/x/">other</a>'
    ).encode()

    async def crawl(url):  # type: ignore[no-untyped-def]
        if url == f"{_FAQ}7":
            raise h._FaqNotFoundError(url)
        return [], page, None

    await _run_handler(
        {"autoContinue": True, "chainsLeft": 3},
        monkeypatch,
        [],
        queue=[f"{base}/a/", f"{_FAQ}7", f"{_FAQ}8"],
        crawl_fn=crawl,
    )
    _run_handler.report.assert_called_once_with(  # type: ignore[attr-defined]
        [
            (f"{_FAQ}7", f"{_FAQ}8", "Welcome期間"),
            (f"{_FAQ}7", f"{base}/a/", "Welcome期間"),
            (f"{_FAQ}7", f"{base}/x/", "Welcome期間"),  # reached through the link on /a/
        ],
        incomplete=False,
    )
    cleared = _run_handler.link_store.save.await_args.args[0]  # type: ignore[attr-defined]
    assert not cleared.links and not cleared.missing


async def test_an_unfinished_cycle_keeps_its_faq_links_and_reports_nothing(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from src.crawler.faq_links import FaqLinkLog

    base = "https://www.jibunbank.co.jp"
    earlier = FaqLinkLog()
    earlier.missing.add(f"{_FAQ}9")

    async def crawl(url):  # type: ignore[no-untyped-def]
        return [], f'<a href="{_FAQ}7">t</a>'.encode(), None

    await _run_handler(
        {"autoContinue": True, "chainsLeft": 3},
        monkeypatch,
        [],
        queue=[f"{base}/a/", f"{base}/b/"],
        crawl_fn=crawl,
        link_log=earlier,
        remaining_ms=[900_000, 0],
    )
    _run_handler.report.assert_not_called()  # type: ignore[attr-defined]
    _run_handler.link_store.load.assert_awaited_once_with(expected=True)  # type: ignore[attr-defined]
    saved = _run_handler.link_store.save.await_args.args[0]  # type: ignore[attr-defined]
    assert saved.links == {f"{_FAQ}7": {f"{base}/a/": "t"}}
    assert saved.missing == {f"{_FAQ}9"}


async def test_a_fresh_cycle_starts_an_empty_faq_link_log(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    await _run_handler({"autoContinue": True}, monkeypatch, [], visited=set())
    _run_handler.link_store.load.assert_not_awaited()  # type: ignore[attr-defined]


async def test_faq_links_are_saved_and_reported_before_the_state(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Once the state marks a page visited it is not read again this cycle."""
    from src.crawler import handler as h

    order: list[str] = []
    real = h._report_dead_faq_links

    async def report(*args, **kwargs):  # type: ignore[no-untyped-def]
        order.append("links")
        await real(*args, **kwargs)

    async def save_state(*args):  # type: ignore[no-untyped-def]
        order.append("state")

    with patch.object(h, "_report_dead_faq_links", report):
        await _run_handler(
            {"autoContinue": True, "chainsLeft": 3}, monkeypatch, [], on_state_save=save_state
        )
    assert order == ["links", "state"]


async def test_links_to_the_www_help_host_are_recorded_under_the_swept_host() -> None:
    from src.crawler import handler as h
    from src.crawler.faq_links import FaqLinkLog
    from src.crawler.parser import ContentParser

    log = FaqLinkLog()
    html = b'<a href="https://www.help.jibunbank.co.jp/faq_detail.html?id=5&page=2">t</a>'
    h._record_faq_links(log, ContentParser(), html, "https://www.jibunbank.co.jp/a/")
    assert log.links == {f"{_FAQ}5": {"https://www.jibunbank.co.jp/a/": "t"}}


def test_invoke_embedder_sends_page_versions_and_restamps(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from src.crawler.handler import _EMBEDDER_RESTAMP_BATCH_SIZE

    monkeypatch.setenv("EMBEDDER_FUNCTION_NAME", "embedder-fn")
    changed = [
        ContentChunk(chunk_id="p#1", source_url="https://x/", index=1, text="t",
                     content_hash="h1", page_version="v2", page_chunks=2)
    ]
    restamped = [
        ContentChunk(chunk_id=f"q{i}#0", source_url="https://x/", index=0, text="t",
                     content_hash="h", page_version="v2", page_chunks=2)
        for i in range(_EMBEDDER_RESTAMP_BATCH_SIZE + 1)
    ]
    lambda_client = MagicMock()
    with patch("src.crawler.handler.boto3.client", return_value=lambda_client):
        _invoke_embedder(
            DiffResult(added=[], changed=changed, deleted=[], restamped=restamped)
        )
    payloads = [
        json.loads(call.kwargs["Payload"].decode("utf-8"))
        for call in lambda_client.invoke.call_args_list
    ]
    assert payloads[0]["upsert"][0]["pageVersion"] == "v2"
    assert payloads[0]["upsert"][0]["pageChunks"] == 2
    assert [len(p["restamp"]) for p in payloads] == [_EMBEDDER_RESTAMP_BATCH_SIZE, 1]
    assert payloads[1]["restamp"][0] == {"chunkId": f"q{_EMBEDDER_RESTAMP_BATCH_SIZE}#0",
                                         "contentHash": "h", "pageVersion": "v2",
                                         "pageChunks": 2}


def test_embedder_payloads_stay_under_the_size_limit() -> None:
    from src.crawler.handler import _EMBEDDER_PAYLOAD_MAX_BYTES, _embedder_payloads

    # 50 chunks of 1,500 Japanese characters, with long titles, come close to
    # 1 MB alone; with 1,000 restamps beside them they went over.
    upserts = [
        {"chunkId": f"p{i}#0", "sourceUrl": "https://x/", "index": 0, "text": "あ" * 1500,
         "contentHash": "h" * 64, "title": "い" * 1500, "pageVersion": "v" * 64, "pageChunks": 1}
        for i in range(120)
    ]
    restamps = [
        {"chunkId": f"q{i}#0", "contentHash": "h" * 64, "pageVersion": "v" * 64, "pageChunks": 2}
        for i in range(1500)
    ]
    deletes = [f"d{i}#0" for i in range(2500)]
    payloads = _embedder_payloads(upserts, deletes, restamps)
    assert all(
        len(json.dumps(p).encode("utf-8")) <= _EMBEDDER_PAYLOAD_MAX_BYTES for p in payloads
    )
    assert [u for p in payloads for u in p["upsert"]] == upserts
    assert [d for p in payloads for d in p["delete"]] == deletes
    assert [r for p in payloads for r in p.get("restamp", [])] == restamps
    assert all(len(p["upsert"]) <= 50 for p in payloads)
    assert _embedder_payloads([], [], []) == [{"upsert": [], "delete": []}]


async def test_a_stale_chunk_on_an_unreachable_url_is_not_forgotten(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from unittest.mock import AsyncMock

    from src.crawler import handler as h

    monkeypatch.setenv("VECTOR_STORE_TABLE_NAME", "v")
    missing = {"gone#0": "http://www.jibunbank.co.jp/a/", "stale#0": "http://www.jibunbank.co.jp/b/"}

    async def find(diff: object, vector: object, stale: set[str]) -> dict[str, str]:
        stale.add("stale#0")  # still in the VectorStore
        return missing

    forget = AsyncMock()
    with (
        patch.object(h.boto3, "resource"),
        patch.object(h, "find_unindexed", find),
        patch.object(h, "mark_unindexed", AsyncMock()),
        patch.object(h, "forget", forget),
    ):
        await h._unindexed_page_urls(MagicMock(), {"www.jibunbank.co.jp"})
    forget.assert_awaited_once_with(ANY, ["gone#0"])


async def test_at_most_max_stale_per_run_stale_chunks_are_resent(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from unittest.mock import AsyncMock

    from src.crawler import handler as h

    monkeypatch.setenv("VECTOR_STORE_TABLE_NAME", "v")
    monkeypatch.setattr(h, "MAX_STALE_PER_RUN", 3)
    base = "https://www.jibunbank.co.jp"
    found = {f"s{i}#0": f"{base}/s{i}/" for i in range(10)}
    found["gone#0"] = f"{base}/gone/"
    found["off#0"] = "http://www.jibunbank.co.jp/off/"  # stale, but no crawl reads it

    async def find(diff: object, vector: object, stale: set[str]) -> dict[str, str]:
        stale.update(cid for cid in found if cid != "gone#0")
        return found

    mark, forget = AsyncMock(), AsyncMock()
    with (
        patch.object(h.boto3, "resource"),
        patch.object(h, "find_unindexed", find),
        patch.object(h, "mark_unindexed", mark),
        patch.object(h, "forget", forget),
    ):
        await h._unindexed_page_urls(MagicMock(), {"www.jibunbank.co.jp"})
    assert mark.await_args is not None
    marked = mark.await_args.args[1]
    assert "gone#0" in marked  # absent chunks are not capped
    assert len([cid for cid in marked if cid.startswith("s")]) == 3
    assert "off#0" not in marked  # the places go to chunks a crawl can read
    forget.assert_awaited_once_with(ANY, [])


def test_cap_stale_picks_whole_pages() -> None:
    from src.crawler import handler as h

    base = "https://www.jibunbank.co.jp"
    resend = {f"p{p}#{c}": f"{base}/p{p}/" for p in range(40) for c in range(20)}
    resend["gone#0"] = f"{base}/gone/"
    stale = set(resend) - {"gone#0"}
    for _ in range(20):
        kept = h._cap_stale(resend, stale)
        assert "gone#0" in kept
        per_page: dict[str, int] = {}
        for cid, url in kept.items():
            if cid in stale:
                per_page[url] = per_page.get(url, 0) + 1
        assert set(per_page.values()) == {20}  # no page is resent in part
        assert sum(per_page.values()) == h.MAX_STALE_PER_RUN
