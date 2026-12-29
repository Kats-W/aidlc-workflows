# ruff: noqa: RUF001  -- Japanese date text uses full-width punctuation
"""Unit tests for :mod:`src.vector_store.searcher` (cosine search + /tmp cache)."""

from __future__ import annotations

import json
import os
import time
from datetime import date
from unittest.mock import AsyncMock

import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from src.common.errors import ObjectNotFoundError, S3AccessError, SearchError
from src.vector_store.searcher import (
    CACHE_META,
    CACHE_TS,
    CACHE_VECTORS,
    CosineSimilaritySearcher,
    source_weight,
)
from src.vector_store.vector_cache_store import build_matrix_and_meta


@pytest.fixture(autouse=True)
def _clean_cache():  # type: ignore[no-untyped-def]
    for path in (CACHE_VECTORS, CACHE_META, CACHE_TS):
        if os.path.exists(path):
            os.remove(path)
    yield
    for path in (CACHE_VECTORS, CACHE_META, CACHE_TS):
        if os.path.exists(path):
            os.remove(path)


def _store_with(items: list[dict]) -> object:
    store = type("S", (), {})()
    store.scan_all = AsyncMock(return_value=items)  # type: ignore[attr-defined]
    texts = {
        it["chunkId"]: {"text": it.get("text", ""), "title": it.get("title", "")}
        for it in items
    }
    store.batch_get_texts = AsyncMock(  # type: ignore[attr-defined]
        side_effect=lambda ids: {cid: texts[cid] for cid in ids if cid in texts}
    )
    return store


def _cache_store_with(read_result: object) -> object:
    """Build a fake :class:`VectorCacheS3Store` whose ``read`` returns or raises."""
    cache_store = type("CS", (), {})()
    if isinstance(read_result, BaseException):
        cache_store.read = AsyncMock(side_effect=read_result)  # type: ignore[attr-defined]
    else:
        cache_store.read = AsyncMock(return_value=read_result)  # type: ignore[attr-defined]
    return cache_store


CORPUS = [
    {"chunkId": "a", "sourceUrl": "u-a", "text": "alpha", "embedding": [1.0, 0.0, 0.0]},
    {"chunkId": "b", "sourceUrl": "u-b", "text": "beta", "embedding": [0.0, 1.0, 0.0]},
    {"chunkId": "c", "sourceUrl": "u-c", "text": "gamma", "embedding": [0.9, 0.1, 0.0]},
]


async def test_search_top_k_order() -> None:
    s = CosineSimilaritySearcher(_store_with(CORPUS))  # type: ignore[arg-type]
    hits = await s.search([1.0, 0.0, 0.0], top_k=2)
    assert [h.chunk_id for h in hits] == ["a", "c"]
    assert hits[0].score == pytest.approx(1.0)
    assert hits[0].source_url == "u-a"
    assert hits[0].text == "alpha"


async def test_empty_corpus_returns_empty() -> None:
    s = CosineSimilaritySearcher(_store_with([]))  # type: ignore[arg-type]
    assert await s.search([1.0, 0.0, 0.0], top_k=5) == []


async def test_empty_query_raises() -> None:
    s = CosineSimilaritySearcher(_store_with(CORPUS))  # type: ignore[arg-type]
    with pytest.raises(SearchError):
        await s.search([], top_k=5)


async def test_dim_mismatch_raises() -> None:
    s = CosineSimilaritySearcher(_store_with(CORPUS))  # type: ignore[arg-type]
    with pytest.raises(SearchError):
        await s.search([1.0, 0.0], top_k=5)


async def test_cache_is_written_and_reused() -> None:
    store = _store_with(CORPUS)
    s = CosineSimilaritySearcher(store)  # type: ignore[arg-type]
    await s.search([1.0, 0.0, 0.0], top_k=1)
    # Cache files exist.
    assert os.path.exists(CACHE_VECTORS)
    assert os.path.exists(CACHE_META)
    assert os.path.exists(CACHE_TS)
    # Verify cache is JSON (never pickle).
    with open(CACHE_META, encoding="utf-8") as fh:
        meta = json.load(fh)
    assert meta[0]["chunkId"] == "a"
    # Second search must not re-scan the store (served from cache).
    store.scan_all.reset_mock()  # type: ignore[attr-defined]
    await s.search([0.0, 1.0, 0.0], top_k=1)
    store.scan_all.assert_not_called()  # type: ignore[attr-defined]


async def test_cache_ttl_expiry_refreshes() -> None:
    store = _store_with(CORPUS)
    s = CosineSimilaritySearcher(store)  # type: ignore[arg-type]
    await s.search([1.0, 0.0, 0.0], top_k=1)
    # Backdate both /tmp and in-memory timestamps beyond the TTL.
    expired = time.time() - CosineSimilaritySearcher.CACHE_TTL_SECONDS - 1
    with open(CACHE_TS, "w", encoding="utf-8") as fh:
        fh.write(str(expired))
    s._mem_ts = expired
    store.scan_all.reset_mock()  # type: ignore[attr-defined]
    await s.search([1.0, 0.0, 0.0], top_k=1)
    store.scan_all.assert_called_once()  # type: ignore[attr-defined]


async def test_ensure_cache_loaded_warms_tmp_for_search() -> None:
    """ensure_cache_loaded() downloads from S3 → /tmp; search uses /tmp."""
    matrix, meta = build_matrix_and_meta(CORPUS)
    store = _store_with(CORPUS)
    cache_store = _cache_store_with((matrix, meta))
    s = CosineSimilaritySearcher(store, cache_store)  # type: ignore[arg-type]
    await s.ensure_cache_loaded()
    assert os.path.exists(CACHE_VECTORS)
    assert os.path.exists(CACHE_META)
    # Search must use /tmp cache, not call S3 read again or DynamoDB scan.
    cache_store.read.reset_mock()  # type: ignore[attr-defined]
    hits = await s.search([1.0, 0.0, 0.0], top_k=1)
    assert hits[0].chunk_id == "a"
    cache_store.read.assert_not_called()  # type: ignore[attr-defined]
    store.scan_all.assert_not_called()  # type: ignore[attr-defined]


async def test_ensure_cache_loaded_skips_when_tmp_valid() -> None:
    """If /tmp cache is already valid, ensure_cache_loaded() is a no-op."""
    matrix, meta = build_matrix_and_meta(CORPUS)
    store = _store_with(CORPUS)
    cache_store = _cache_store_with((matrix, meta))
    s = CosineSimilaritySearcher(store, cache_store)  # type: ignore[arg-type]
    await s.ensure_cache_loaded()
    cache_store.read.reset_mock()  # type: ignore[attr-defined]
    await s.ensure_cache_loaded()
    cache_store.read.assert_not_called()  # type: ignore[attr-defined]


async def test_ensure_cache_loaded_handles_s3_missing() -> None:
    """S3 cache not found → ensure_cache_loaded logs warning, search returns empty."""
    store = _store_with(CORPUS)
    cache_store = _cache_store_with(ObjectNotFoundError("not built yet"))
    s = CosineSimilaritySearcher(store, cache_store)  # type: ignore[arg-type]
    await s.ensure_cache_loaded()
    assert not os.path.exists(CACHE_VECTORS)
    hits = await s.search([1.0, 0.0, 0.0], top_k=1)
    assert hits == []
    store.scan_all.assert_not_called()  # type: ignore[attr-defined]


async def test_ensure_cache_loaded_handles_row_mismatch() -> None:
    """Row mismatch in S3 cache → not written to /tmp, search returns empty."""
    matrix, meta = build_matrix_and_meta(CORPUS)
    mismatched = (matrix, meta[:-1])
    store = _store_with(CORPUS)
    cache_store = _cache_store_with(mismatched)
    s = CosineSimilaritySearcher(store, cache_store)  # type: ignore[arg-type]
    await s.ensure_cache_loaded()
    assert not os.path.exists(CACHE_VECTORS)
    hits = await s.search([1.0, 0.0, 0.0], top_k=1)
    assert hits == []
    store.scan_all.assert_not_called()  # type: ignore[attr-defined]


async def test_ensure_cache_loaded_handles_s3_error() -> None:
    """S3 access error → ensure_cache_loaded logs warning, search returns empty."""
    store = _store_with(CORPUS)
    cache_store = _cache_store_with(S3AccessError("boom"))
    s = CosineSimilaritySearcher(store, cache_store)  # type: ignore[arg-type]
    await s.ensure_cache_loaded()
    assert not os.path.exists(CACHE_VECTORS)
    hits = await s.search([1.0, 0.0, 0.0], top_k=1)
    assert hits == []
    store.scan_all.assert_not_called()  # type: ignore[attr-defined]


async def test_search_without_cache_warm_returns_empty_when_s3_configured() -> None:
    """If ensure_cache_loaded wasn't called, search returns empty (not slow scan)."""
    store = _store_with(CORPUS)
    cache_store = _cache_store_with((np.empty((0, 0)), []))
    s = CosineSimilaritySearcher(store, cache_store)  # type: ignore[arg-type]
    hits = await s.search([1.0, 0.0, 0.0], top_k=1)
    assert hits == []
    store.scan_all.assert_not_called()  # type: ignore[attr-defined]


def test_cosine_self_similarity_is_one() -> None:
    @settings(max_examples=30, deadline=None)
    @given(
        vec=st.lists(
            st.floats(min_value=-100, max_value=100, allow_nan=False, allow_infinity=False),
            min_size=2,
            max_size=8,
        )
    )
    def _prop(vec: list[float]) -> None:
        v = np.asarray(vec, dtype=np.float64)
        if np.linalg.norm(v) == 0:
            return  # zero vector has no defined cosine
        s = CosineSimilaritySearcher(_store_with([]))  # type: ignore[arg-type]
        scores = s._cosine_scores(v.reshape(1, -1), v)
        assert scores[0] == pytest.approx(1.0, abs=1e-6)

    _prop()


def test_source_weight_prefers_authoritative_over_column_and_campaign() -> None:
    # Authoritative rate/product/FAQ pages weigh above 1; column below; campaign lowest.
    assert source_weight("https://www.jibunbank.co.jp/interest_and_commission/interest/") > 1.0
    assert source_weight("https://www.jibunbank.co.jp/products/homeloan/") > 1.0
    assert source_weight("https://help.jibunbank.co.jp/faq_detail.html?id=1") > 1.0
    assert source_weight("https://www.jibunbank.co.jp/column/article/00471/") < 1.0
    campaign = source_weight("https://www.jibunbank.co.jp/campaign/2026/x/")
    assert campaign < source_weight("https://www.jibunbank.co.jp/column/article/1/")
    assert source_weight("https://www.jibunbank.co.jp/other/") == 1.0


async def test_search_reweights_authoritative_above_column() -> None:
    # Column chunk has higher raw cosine, but the authoritative page wins after
    # source weighting, so it is returned first.
    items = [
        {"chunkId": "col", "sourceUrl": "https://www.jibunbank.co.jp/column/a/",
         "text": "col", "embedding": [1.0, 0.0]},
        {"chunkId": "auth", "sourceUrl": "https://www.jibunbank.co.jp/interest_and_commission/interest/",
         "text": "auth", "embedding": [0.94, 0.34]},
    ]
    searcher = CosineSimilaritySearcher(_store_with(items))  # type: ignore[arg-type]
    hits = await searcher.search([1.0, 0.0], top_k=2)
    assert hits[0].chunk_id == "auth"  # reweighted above the higher-cosine column


def test_source_weight_ranks_programs_between_campaigns_and_neutral_pages() -> None:
    # Standing programs often state no period; the campaign-level penalty pushed
    # them out of the answer sources. Ended ones are dropped by their period.
    campaign = source_weight("https://www.jibunbank.co.jp/campaign/2026/x/")
    for url in (
        "https://www.jibunbank.co.jp/program/ginpay/",
        "https://www.jibunbank.co.jp/landing/kinri_up_tokuten/",
        "https://www.jibunbank.co.jp/fair/20161201_winter_bonus/",
    ):
        assert campaign < source_weight(url) < 1.0


@pytest.mark.parametrize("path", ["/landing/stale_lp/", "/program/stale/", "/fair/stale/"])
async def test_canonical_page_outranks_a_slightly_closer_undated_offer_page(path: str) -> None:
    items = [
        {"chunkId": "lp", "sourceUrl": "https://www.jibunbank.co.jp" + path,
         "text": "lp", "embedding": [0.99, 0.141]},
        {"chunkId": "prod", "sourceUrl": "https://www.jibunbank.co.jp/products/yen_deposit/",
         "text": "prod", "embedding": [0.85, 0.527]},
    ]
    searcher = CosineSimilaritySearcher(_store_with(items))  # type: ignore[arg-type]
    hits = await searcher.search([1.0, 0.0], top_k=2, today=_TODAY)
    assert [h.chunk_id for h in hits] == ["prod", "lp"]


_TODAY = date(2026, 12, 13)


def _corpus(*rows: tuple[str, str, str, list[float]]) -> list[dict]:
    return [
        {"chunkId": cid, "sourceUrl": url, "text": text, "embedding": emb}
        for cid, url, text, emb in rows
    ]


async def test_search_never_returns_archived_pages() -> None:
    items = _corpus(
        ("old", "https://x/program/foreign_deposit_debut/old/201803/", "特典", [1.0, 0.0, 0.0]),
        ("cur", "https://x/products/foreign_deposit/", "外貨預金", [0.6, 0.4, 0.0]),
    )
    s = CosineSimilaritySearcher(_store_with(items))  # type: ignore[arg-type]
    hits = await s.search([1.0, 0.0, 0.0], top_k=5, today=_TODAY)
    assert [h.chunk_id for h in hits] == ["cur"]


_NOV_COHORT = (
    "デビュー応援定期預金 本ページは2026年11月1日～2026年11月30日までに当社の口座を"
    "開設されたお客さまが対象となります。 口座開設日から、口座開設日の翌々月末まで "
    "1年もの円定期預金に 年1.90％の特別金利を適用いたします。"
)


@pytest.mark.parametrize(
    ("today", "kept"),
    [(date(2026, 12, 29), True), (date(2027, 1, 31), True), (date(2027, 2, 1), False)],
)
async def test_archived_page_for_an_opening_window_is_kept_until_its_deadline(
    today: date, kept: bool
) -> None:
    items = _corpus(
        ("nov", "https://x/program/20250301_debut/old/202611/", _NOV_COHORT, [1.0, 0.0, 0.0]),
        ("cur", "https://x/products/yen_deposit/", "円預金", [0.6, 0.4, 0.0]),
    )
    s = CosineSimilaritySearcher(_store_with(items))  # type: ignore[arg-type]
    hits = await s.search([1.0, 0.0, 0.0], top_k=5, today=today)
    assert {h.chunk_id for h in hits} == ({"nov", "cur"} if kept else {"cur"})


async def test_archived_page_with_no_deadline_stays_out() -> None:
    # An undated old program page is not kept on a guess, nor is an archived
    # page outside the offer paths, whatever its text says.
    items = _corpus(
        ("undated", "https://x/program/debut/old/201602/", "デビュー応援", [1.0, 0.0, 0.0]),
        ("plain", "https://x/products/yen_deposit/old/", _NOV_COHORT, [0.99, 0.1, 0.0]),
        ("cur", "https://x/products/yen_deposit/", "円預金", [0.6, 0.4, 0.0]),
    )
    s = CosineSimilaritySearcher(_store_with(items))  # type: ignore[arg-type]
    hits = await s.search([1.0, 0.0, 0.0], top_k=5, today=date(2026, 12, 29))
    assert [h.chunk_id for h in hits] == ["cur"]


async def test_search_drops_time_bound_pages_whose_period_ended() -> None:
    items = _corpus(
        (
            "ended",
            "https://x/program/set_deposit/foreign_deposit/",
            "円定期セットキャンペーン 2021年12月1日(水)～2022年1月31日(月)",
            [1.0, 0.0, 0.0],
        ),
        (
            "running",
            "https://x/campaign/2026/winter/",
            "冬の特別企画 2026年11月1日～2027年1月31日",
            [0.95, 0.05, 0.0],
        ),
        ("undated", "https://x/landing/fuyubo/", "冬の特別企画", [0.9, 0.1, 0.0]),
        # A past date on a non-campaign page is history, not an offer: kept.
        (
            "rate",
            "https://x/products/yen_deposit/",
            "2021年12月1日～2022年1月31日の金利",
            [0.85, 0.15, 0.0],
        ),
    )
    s = CosineSimilaritySearcher(_store_with(items))  # type: ignore[arg-type]
    hits = await s.search([1.0, 0.0, 0.0], top_k=5, today=_TODAY)
    # "rate" ranks first: product pages outweigh time-bound ones.
    # /landing/ is down-weighted less than /campaign/.
    assert [h.chunk_id for h in hits] == ["rate", "undated", "running"]


async def test_search_reaches_past_many_expired_candidates() -> None:
    # 20 expired offers outrank the one valid page: the search keeps screening
    # past the first batch (top_k * 3 + 5 = 20 candidates) instead of
    # returning nothing.
    expired = [
        (f"e{i}", f"https://x/campaign/2020/{i}/", "2020年1月1日～2020年2月1日", [1.0, 0.0, 0.0])
        for i in range(20)
    ]
    items = _corpus(*expired, ("ok", "https://x/products/a/", "a", [0.5, 0.5, 0.0]))
    s = CosineSimilaritySearcher(_store_with(items))  # type: ignore[arg-type]
    hits = await s.search([1.0, 0.0, 0.0], top_k=5, today=_TODAY)
    assert [h.chunk_id for h in hits] == ["ok"]


async def test_search_fills_top_k_past_dropped_candidates() -> None:
    expired = [
        (f"e{i}", f"https://x/campaign/2020/{i}/", "2020年1月1日～2020年2月1日", [1.0, 0.0, 0.0])
        for i in range(3)
    ]
    items = _corpus(
        *expired, ("a", "u-a", "alpha", [0.5, 0.5, 0.0]), ("b", "u-b", "b", [0.1, 0.9, 0.0])
    )
    s = CosineSimilaritySearcher(_store_with(items))  # type: ignore[arg-type]
    hits = await s.search([1.0, 0.0, 0.0], top_k=2, today=_TODAY)
    assert [h.chunk_id for h in hits] == ["a", "b"]


async def test_search_judges_a_time_bound_page_on_all_its_chunks() -> None:
    # The period is only in the page's first chunk; the chunk that matches the
    # query has no date. The whole page has ended, so neither is returned.
    page = "https://x/campaign/2021/winter/"
    items = _corpus(
        ("head", page, "冬のキャンペーン 2021年12月1日～2022年1月31日", [0.0, 0.0, 1.0]),
        ("detail", page, "特典の詳細", [1.0, 0.0, 0.0]),
        ("rate", "https://x/products/yen_deposit/", "金利", [0.7, 0.3, 0.0]),
    )
    store = _store_with(items)
    s = CosineSimilaritySearcher(store)  # type: ignore[arg-type]
    hits = await s.search([1.0, 0.0, 0.0], top_k=1, today=_TODAY)
    assert [h.chunk_id for h in hits] == ["rate"]
    read = store.batch_get_texts.call_args.args[0]  # type: ignore[attr-defined]
    assert "head" in read and len(read) == len(set(read))


async def test_search_reuses_page_verdicts_across_searches(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import src.vector_store.searcher as searcher_mod

    judged: list[str] = []
    real = searcher_mod.has_expired

    def counting(text: str, day: date) -> bool:
        judged.append(text)
        return real(text, day)

    monkeypatch.setattr(searcher_mod, "has_expired", counting)
    page = "https://x/campaign/2021/winter/"
    items = _corpus(
        ("head", page, "冬のキャンペーン 2021年12月1日～2022年1月31日", [0.0, 0.0, 1.0]),
        ("detail", page, "特典の詳細", [1.0, 0.0, 0.0]),
        ("rate", "https://x/products/yen_deposit/", "金利", [0.7, 0.3, 0.0]),
    )
    s = CosineSimilaritySearcher(_store_with(items))  # type: ignore[arg-type]
    await s.search([1.0, 0.0, 0.0], top_k=1, today=_TODAY)
    hits = await s.search([1.0, 0.0, 0.0], top_k=1, today=_TODAY)
    assert [h.chunk_id for h in hits] == ["rate"]
    assert len(judged) == 1  # the second search used the cached verdict
    await s.search([1.0, 0.0, 0.0], top_k=1, today=date(2027, 1, 1))
    assert len(judged) == 2  # a new day judges again


async def test_search_does_not_cache_a_page_it_could_not_read_fully() -> None:
    page = "https://x/campaign/2021/winter/"
    items = _corpus(
        ("head", page, "冬のキャンペーン 2021年12月1日～2022年1月31日", [0.0, 0.0, 1.0]),
        ("detail", page, "特典の詳細", [1.0, 0.0, 0.0]),
    )
    store = _store_with(items)
    full = store.batch_get_texts.side_effect  # type: ignore[attr-defined]
    # First read loses the dated chunk (left unprocessed by DynamoDB).
    store.batch_get_texts.side_effect = [  # type: ignore[attr-defined]
        {"detail": {"text": "特典の詳細", "title": ""}},
    ]
    s = CosineSimilaritySearcher(store)  # type: ignore[arg-type]
    first = await s.search([1.0, 0.0, 0.0], top_k=1, today=_TODAY)
    assert [h.chunk_id for h in first] == ["detail"]  # judged on what was read
    assert s._page_expired == {}  # a partial read is never cached
    store.batch_get_texts.side_effect = full  # type: ignore[attr-defined]
    assert await s.search([1.0, 0.0, 0.0], top_k=1, today=_TODAY) == []


async def test_search_does_not_publish_a_verdict_for_a_day_that_has_passed() -> None:
    page = "https://x/campaign/2026/winter/"
    items = _corpus(
        ("offer", page, "冬のキャンペーン 2026年12月1日～2026年12月13日", [1.0, 0.0, 0.0]),
    )
    store = _store_with(items)
    full = store.batch_get_texts.side_effect  # type: ignore[attr-defined]
    s = CosineSimilaritySearcher(store)  # type: ignore[arg-type]

    async def read_then_day_changes(ids):  # type: ignore[no-untyped-def]
        # While this search awaits its read, another search starts the next day.
        await s.search([0.0, 1.0, 0.0], top_k=1, today=date(2026, 12, 14))
        return full(ids)

    calls = {"n": 0}

    async def dispatch(ids):  # type: ignore[no-untyped-def]
        calls["n"] += 1
        if calls["n"] == 1:
            return await read_then_day_changes(ids)
        return full(ids)

    store.batch_get_texts = dispatch  # type: ignore[attr-defined]
    hits = await s.search([1.0, 0.0, 0.0], top_k=1, today=_TODAY)
    assert [h.chunk_id for h in hits] == ["offer"]  # still running on 12-13
    # The 12-13 "current" verdict must not be cached for 12-14, when it ended.
    assert s._page_expired == {page: True}


async def test_expired_archived_page_cannot_use_up_the_candidates() -> None:
    # 650 chunks of one expired old program page outrank the one live page,
    # more than the rounds could reach chunk by chunk: once judged, the whole
    # page is masked out and the next candidates are taken.
    old = "https://x/program/debut/old/201602/"
    chunks = [(f"o{i}", old, "デビュー応援", [1.0, 0.0, 0.0]) for i in range(650)]
    items = _corpus(*chunks, ("ok", "https://x/products/a/", "a", [0.5, 0.5, 0.0]))
    store = _store_with(items)
    s = CosineSimilaritySearcher(store)  # type: ignore[arg-type]
    hits = await s.search([1.0, 0.0, 0.0], top_k=5, today=_TODAY)
    assert [h.chunk_id for h in hits] == ["ok"]
    # The same day, the cached verdict keeps the page out before any read.
    store.batch_get_texts.reset_mock()  # type: ignore[attr-defined]
    hits = await s.search([1.0, 0.0, 0.0], top_k=5, today=_TODAY)
    assert [h.chunk_id for h in hits] == ["ok"]
    read = [
        cid
        for call in store.batch_get_texts.call_args_list  # type: ignore[attr-defined]
        for cid in call.args[0]
    ]
    assert read == ["ok"]


async def test_archived_page_too_long_to_read_whole_stays_out() -> None:
    # Its opening window is open, but chunks past the read limit are unseen.
    page = "https://x/program/20250301_debut/old/202611/"
    chunks = [("w0", page, _NOV_COHORT, [1.0, 0.0, 0.0])] + [
        (f"w{i}", page, "詳細", [0.0, 0.0, 1.0]) for i in range(1, 70)
    ]
    items = _corpus(*chunks, ("cur", "https://x/products/yen_deposit/", "円預金", [0.6, 0.4, 0.0]))
    s = CosineSimilaritySearcher(_store_with(items))  # type: ignore[arg-type]
    hits = await s.search([1.0, 0.0, 0.0], top_k=5, today=date(2026, 12, 29))
    assert [h.chunk_id for h in hits] == ["cur"]


async def test_index_rebuilt_during_a_search_does_not_mask_the_wrong_rows() -> None:
    # While this search awaits a read, another one indexes a new corpus where
    # the expired page sits on the row the live page has here.
    old = "https://x/program/debut/old/201602/"
    chunks = [(f"o{i}", old, "デビュー応援", [1.0, 0.0, 0.0]) for i in range(200)]
    items = _corpus(*chunks, ("ok", "https://x/products/a/", "a", [0.5, 0.5, 0.0]))
    store = _store_with(items)
    s = CosineSimilaritySearcher(store)  # type: ignore[arg-type]
    other = [{"chunkId": f"n{i}", "sourceUrl": "https://x/products/n/"} for i in range(200)]
    other.append({"chunkId": "o0", "sourceUrl": old})
    read = store.batch_get_texts.side_effect  # type: ignore[attr-defined]

    def swap_then_read(ids: list[str]) -> dict:
        s._corpus_index(other)
        return read(ids)

    store.batch_get_texts.side_effect = swap_then_read  # type: ignore[attr-defined]
    hits = await s.search([1.0, 0.0, 0.0], top_k=5, today=_TODAY)
    assert [h.chunk_id for h in hits] == ["ok"]


async def test_archived_page_with_a_chunk_unread_stays_out() -> None:
    # The chunk that closes the offer could not be read: the page is not kept
    # on its first chunk alone, and the verdict is judged again next time.
    page = "https://x/program/20250301_debut/old/202611/"
    items = _corpus(
        ("w0", page, _NOV_COHORT, [1.0, 0.0, 0.0]),
        ("w1", page, "本商品の預入れは2026年12月31日まで", [0.0, 0.0, 1.0]),
        ("cur", "https://x/products/yen_deposit/", "円預金", [0.1, 0.9, 0.0]),
    )
    store = _store_with(items)
    read = store.batch_get_texts.side_effect  # type: ignore[attr-defined]
    store.batch_get_texts.side_effect = lambda ids: {  # type: ignore[attr-defined]
        k: v for k, v in read(ids).items() if k != "w1"
    }
    s = CosineSimilaritySearcher(store)  # type: ignore[arg-type]
    hits = await s.search([1.0, 0.0, 0.0], top_k=1, today=date(2026, 12, 29))
    assert [h.chunk_id for h in hits] == ["cur"]
    assert page not in s._page_expired
