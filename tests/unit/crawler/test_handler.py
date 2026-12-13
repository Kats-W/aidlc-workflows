"""Unit tests for :mod:`src.crawler.handler` URL normalization and BFS state."""

from __future__ import annotations

import json
from collections import deque
from unittest.mock import MagicMock, patch

from botocore.exceptions import ClientError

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


def _follow(stub: str, target: str, reg, visited: set[str], queue: deque[str] | None = None):  # type: ignore[no-untyped-def]
    from src.crawler.handler import _follow_redirect_stub

    q: deque[str] = queue if queue is not None else deque()
    queued: set[str] = set(q)
    _follow_redirect_stub(
        stub, target, "旧名", reg, {"www.jibunbank.co.jp"}, q, queued, visited
    )
    return q


def test_redirect_stub_enqueues_its_target_with_the_name() -> None:
    from src.crawler.aliases import AliasRegistry

    reg = AliasRegistry()
    q = _follow(
        "https://www.jibunbank.co.jp/program/ginpay/",
        "http://www.jibunbank.co.jp/landing/kinri_up_tokuten/?x=1",
        reg,
        set(),
    )
    assert list(q) == ["https://www.jibunbank.co.jp/landing/kinri_up_tokuten/"]
    assert reg.names_for("https://www.jibunbank.co.jp/landing/kinri_up_tokuten/") == ["旧名"]


def test_target_crawled_before_the_new_name_is_crawled_again_once() -> None:
    from src.crawler.aliases import AliasRegistry

    target = "https://www.jibunbank.co.jp/landing/t/"
    reg = AliasRegistry()
    visited = {target}
    q = _follow("https://www.jibunbank.co.jp/s/", target, reg, visited)
    assert list(q) == [target] and target not in visited
    visited.add(target)
    q2 = _follow("https://www.jibunbank.co.jp/s/", target, reg, visited)
    assert list(q2) == []  # same name again: no second re-crawl


def test_stub_that_stops_redirecting_sends_its_old_target_back_to_the_queue() -> None:
    from src.crawler.aliases import AliasRegistry
    from src.crawler.handler import _crawl_again

    site = "https://www.jibunbank.co.jp"
    reg = AliasRegistry({f"{site}/t/": {f"{site}/s/": "旧名"}})
    q: deque[str] = deque()
    visited = {f"{site}/t/"}
    _crawl_again(reg.forget(f"{site}/s/"), q, set(), visited)
    assert list(q) == [f"{site}/t/"] and not visited


def test_redirect_to_another_host_is_not_followed() -> None:
    from src.crawler.aliases import AliasRegistry

    site = "https://www.jibunbank.co.jp"
    reg = AliasRegistry({f"{site}/t/": {f"{site}/s/": "旧"}})
    q = _follow("https://www.jibunbank.co.jp/s/", "https://other.example/x/", reg, set())
    # Not followed; the page that carried the name is crawled again without it.
    assert list(q) == [f"{site}/t/"] and reg.to_dict() == {}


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
    with patch("src.crawler.handler._fetch", AsyncMock(return_value=(stub, "text/html"))):
        chunks, html, target = await _crawl_url(
            MagicMock(), "https://www.jibunbank.co.jp/s/", guard, ContentParser(), store
        )
    assert chunks == [] and html == stub
    assert target == "https://www.jibunbank.co.jp/t/"
    store.put.assert_not_called()


async def test_crawl_url_prefixes_names_on_a_target() -> None:
    from unittest.mock import AsyncMock

    from src.crawler.aliases import AliasRegistry
    from src.crawler.handler import _crawl_url
    from src.crawler.parser import ContentParser

    site = "https://www.jibunbank.co.jp"
    reg = AliasRegistry({f"{site}/t/": {f"{site}/s/": "旧名"}})
    page = "<html><body>本文</body></html>".encode()
    guard = MagicMock(is_allowed=MagicMock(return_value=True))
    store = MagicMock(put=AsyncMock(), build_key=MagicMock(return_value="k"))
    with patch("src.crawler.handler._fetch", AsyncMock(return_value=(page, "text/html"))):
        chunks, _, target = await _crawl_url(
            MagicMock(), "https://www.jibunbank.co.jp/t/", guard, ContentParser(), store, reg
        )
    assert target is None
    assert chunks[0].text.startswith("【このページで案内している旧ページ】旧名\n")
