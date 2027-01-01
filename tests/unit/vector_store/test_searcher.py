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

import src.vector_store.searcher as searcher_module
from src.common.errors import ObjectNotFoundError, S3AccessError, SearchError
from src.vector_store.searcher import (
    CACHE_META,
    CACHE_TS,
    CACHE_VECTORS,
    CosineSimilaritySearcher,
    is_campaign_query,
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


_RUNNING = "冬のキャンペーン 2026年12月1日（火）～2027年1月31日（日）"


def _campaign_vs_product(camp_text: str = _RUNNING) -> list[dict]:
    # The campaign page is a little closer to the query than the product page
    # that only mentions it.
    return _corpus(
        ("camp", "https://www.jibunbank.co.jp/campaign/2026/winter/", camp_text,
         [0.99, 0.141, 0.0]),
        ("prod", "https://www.jibunbank.co.jp/products/yen_deposit/", "円定期預金",
         [0.95, 0.312, 0.0]),
    )


async def test_campaign_question_ranks_a_closer_campaign_page_first() -> None:
    s = CosineSimilaritySearcher(_store_with(_campaign_vs_product()))  # type: ignore[arg-type]
    hits = await s.search([1.0, 0.0, 0.0], top_k=2, today=_TODAY, campaign_query=True)
    assert [h.chunk_id for h in hits] == ["camp", "prod"]


async def test_other_questions_keep_the_campaign_down_weight() -> None:
    s = CosineSimilaritySearcher(_store_with(_campaign_vs_product()))  # type: ignore[arg-type]
    hits = await s.search([1.0, 0.0, 0.0], top_k=2, today=_TODAY)
    assert [h.chunk_id for h in hits] == ["prod", "camp"]


@pytest.mark.parametrize(
    "camp_text",
    [
        # Entry closed, payout period still running: not a running campaign.
        "エントリー 2026年10月1日～2026年11月30日 特典 2026年12月1日～2027年12月31日",
        # No period stated: cannot be confirmed as running.
        "冬のキャンペーン",
        # Not begun yet.
        "春のキャンペーン 2027年2月1日～2027年3月31日",
    ],
)
async def test_campaign_question_keeps_the_down_weight_unless_running(camp_text: str) -> None:
    store = _store_with(_campaign_vs_product(camp_text))
    s = CosineSimilaritySearcher(store)  # type: ignore[arg-type]
    hits = await s.search([1.0, 0.0, 0.0], top_k=2, today=_TODAY, campaign_query=True)
    assert [h.chunk_id for h in hits] == ["prod", "camp"]


async def test_campaign_question_judges_a_page_on_all_its_chunks(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    # The closed entry period is stated in another chunk of the same page, one
    # outside the candidates, so it is read through the page's chunk index.
    monkeypatch.setattr(searcher_module, "MAX_SEARCH_CANDIDATES", 2)
    items = [
        *_campaign_vs_product("特典 2026年12月1日～2027年12月31日"),
        {"chunkId": "camp-2", "sourceUrl": "https://www.jibunbank.co.jp/campaign/2026/winter/",
         "text": "エントリー 2026年10月1日～2026年11月30日", "embedding": [0.0, 0.0, 1.0]},
    ]
    s = CosineSimilaritySearcher(_store_with(items))  # type: ignore[arg-type]
    hits = await s.search([1.0, 0.0, 0.0], top_k=2, today=_TODAY, campaign_query=True)
    assert [h.chunk_id for h in hits] == ["prod", "camp"]


async def test_campaign_question_needs_the_whole_page_read() -> None:
    # The chunk stating the closed entry is not returned by the read.
    items = [
        *_campaign_vs_product("特典 2026年12月1日～2027年12月31日"),
        {"chunkId": "camp-2", "sourceUrl": "https://www.jibunbank.co.jp/campaign/2026/winter/",
         "text": "エントリー 2026年10月1日～2026年11月30日", "embedding": [0.0, 0.0, 1.0]},
    ]
    store = _store_with(items)
    full = store.batch_get_texts.side_effect  # type: ignore[attr-defined]
    store.batch_get_texts = AsyncMock(  # type: ignore[attr-defined]
        side_effect=lambda ids: {k: v for k, v in full(ids).items() if k != "camp-2"}
    )
    s = CosineSimilaritySearcher(store)  # type: ignore[arg-type]
    hits = await s.search([1.0, 0.0, 0.0], top_k=2, today=_TODAY, campaign_query=True)
    assert [h.chunk_id for h in hits] == ["prod", "camp"]


async def test_campaign_question_keeps_pages_that_lead_without_the_boost(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    # With room for one candidate, the boosted undated campaign page takes it;
    # it then loses the boost, and the product page must still be a candidate.
    monkeypatch.setattr(searcher_module, "MAX_SEARCH_CANDIDATES", 1)
    store = _store_with(_campaign_vs_product("冬のキャンペーン"))
    s = CosineSimilaritySearcher(store)  # type: ignore[arg-type]
    hits = await s.search([1.0, 0.0, 0.0], top_k=1, today=_TODAY, campaign_query=True)
    assert [h.chunk_id for h in hits] == ["prod"]


async def test_campaign_question_survives_a_corpus_swap_during_the_read() -> None:
    # Another search installs a smaller corpus while this one reads its pages.
    store = _store_with(_campaign_vs_product())
    full = store.batch_get_texts.side_effect  # type: ignore[attr-defined]
    s = CosineSimilaritySearcher(store)  # type: ignore[arg-type]

    def read(ids: list[str]) -> dict:
        s._corpus_index([{"chunkId": "x", "sourceUrl": "https://x/products/a/"}])
        return full(ids)

    store.batch_get_texts = AsyncMock(side_effect=read)  # type: ignore[attr-defined]
    hits = await s.search([1.0, 0.0, 0.0], top_k=2, today=_TODAY, campaign_query=True)
    assert [h.chunk_id for h in hits] == ["camp", "prod"]


async def test_campaign_question_still_drops_an_ended_campaign() -> None:
    items = _corpus(
        ("ended", "https://x/campaign/2021/winter/", "2021年12月1日～2022年1月31日",
         [1.0, 0.0, 0.0]),
        ("prod", "https://x/products/yen_deposit/", "円定期預金", [0.6, 0.4, 0.0]),
    )
    s = CosineSimilaritySearcher(_store_with(items))  # type: ignore[arg-type]
    hits = await s.search([1.0, 0.0, 0.0], top_k=5, today=_TODAY, campaign_query=True)
    assert [h.chunk_id for h in hits] == ["prod"]


def test_is_campaign_query() -> None:
    assert is_campaign_query("外貨定期のキャンペーンってやってる")
    assert not is_campaign_query("外貨定期の金利は")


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


def _crawler_chunks(text: str) -> list[str]:
    from src.crawler.parser import ContentParser

    return ContentParser()._chunk(text)


def test_join_page_removes_the_crawler_overlap() -> None:
    text = "".join(f"{i:04d}" for i in range(1000))  # 4000 distinct characters
    chunks = _crawler_chunks(text)
    assert len(chunks) == 3
    numbered = [(f"h#{n}", c) for n, c in enumerate(chunks)]
    assert searcher_module._join_page(numbered) == text


def test_join_page_matches_the_crawler_chunk_sizes() -> None:
    from src.crawler.parser import DEFAULT_MAX_CHARS, DEFAULT_OVERLAP_CHARS

    assert searcher_module._CHUNK_CHARS == DEFAULT_MAX_CHARS
    assert searcher_module._CHUNK_OVERLAP == DEFAULT_OVERLAP_CHARS


def test_join_page_refuses_chunks_that_are_not_the_whole_page() -> None:
    text = "".join(f"{i:04d}" for i in range(1000))
    c = _crawler_chunks(text)
    join = searcher_module._join_page
    # A number missing in between, even when the texts share 200 characters.
    assert join([("h#0", "あ" * 1500), ("h#2", "あ" * 300)]) is None
    assert join([("h#0", c[0]), ("h#2", c[2])]) is None
    # The last chunk held is full length: more may follow it.
    assert join([("h#0", c[0]), ("h#1", c[1])]) is None
    assert join([("h#0", c[0])]) is None
    # Not starting at #0.
    assert join([("h#1", c[1]), ("h#2", c[2])]) is None
    # The overlap does not match.
    assert join([("h#0", c[0]), ("h#1", "x" + c[1][1:])]) is None
    # A chunk with no text.
    assert join([("h#0", "2026年1月1日～2026年1月31日"), ("h#1", " ")]) is None
    # A seam that would make a period out of two fragments.
    assert join([("h#0", "受付:2026年1月1日（"), ("h#1", "木）～2026年1月31日")]) is None
    # Unnumbered ids (not the crawler's) are joined by line breaks.
    assert join([("a", "x"), ("b", "y")]) == "x\ny"


def test_chunk_index_reads_only_an_ascii_number_after_the_hash() -> None:
    assert searcher_module._chunk_index("abc#12") == 12
    assert searcher_module._chunk_index("42") is None
    assert searcher_module._chunk_index("h#²") is None
    assert searcher_module._chunk_index("h#") is None


@pytest.mark.parametrize(
    ("ids", "text1"),
    [
        (["h#0", "h#2"], None),  # #1 is not in the index
        (["h#0", "h#1"], ""),  # #1 came back empty
        (["h#0"], None),  # the last chunk held is full length: #1 is missing
    ],
)
async def test_search_keeps_a_page_it_could_not_read_whole(
    ids: list[str], text1: str | None
) -> None:
    url = "https://www.jibunbank.co.jp/campaign/2026/gap/"
    first = ("2026年1月1日～2026年1月31日" + "説" * 1500)[:1500]
    texts = [first, text1, "詳細"]
    items = [
        {"chunkId": cid, "sourceUrl": url, "text": texts[int(cid[-1])],
         "embedding": [1.0, 0.0, 0.0] if cid == "h#0" else [0.0, 1.0, 0.0]}
        for cid in ids
    ]
    s = CosineSimilaritySearcher(_store_with(items))  # type: ignore[arg-type]
    hits = await s.search([1.0, 0.0, 0.0], top_k=2, today=_TODAY)
    assert "h#0" in {h.chunk_id for h in hits}
    assert s._page_expired == {}


async def test_search_keeps_a_page_it_could_read_only_in_part(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    # Past the chunk limit, an ended period in the first chunks does not drop
    # the page: a later chunk may state one still open.
    monkeypatch.setattr(searcher_module, "MAX_PAGE_CHUNKS_FOR_PERIOD", 1)
    url = "https://www.jibunbank.co.jp/campaign/2026/long/"
    items = [
        {"chunkId": "h#0", "sourceUrl": url, "text": "2026年1月1日～2026年1月31日",
         "embedding": [1.0, 0.0, 0.0]},
        {"chunkId": "h#1", "sourceUrl": url, "text": "2026年12月1日～2027年1月31日",
         "embedding": [0.0, 1.0, 0.0]},
    ]
    s = CosineSimilaritySearcher(_store_with(items))  # type: ignore[arg-type]
    hits = await s.search([1.0, 0.0, 0.0], top_k=2, today=_TODAY)
    assert {h.chunk_id for h in hits} == {"h#0", "h#1"}
    assert s._page_expired == {}  # nothing cached from a partial read


async def test_campaign_question_reads_a_cross_reference_cut_at_a_chunk_end() -> None:
    # The page's own period has not begun. Its first chunk ends inside the
    # sentence that points earlier customers to another page, so on its own that
    # chunk read the earlier period as this page's. The next chunk repeats the
    # first one's last 200 characters (the crawler's overlap) and holds the
    # whole sentence.
    url = "https://www.jibunbank.co.jp/campaign/2026/spring/"
    ref = "2026年12月1日～2027年1月31日までに口座開設されたお客さまはこちらをご確認ください"
    lead = "春のキャンペーン 2027年2月1日～2027年3月31日 "
    head = lead + "説" * (1500 - len(lead) - ref.index("口座") - 2)
    page = head + ref + "詳" * 1500
    assert page[:1500].endswith("までに口座")
    chunks = [page[start : start + 1500] for start in range(0, len(page), 1300)]
    items = [
        {"chunkId": f"h#{n}", "sourceUrl": url, "text": text,
         "embedding": [0.99, 0.141, 0.0] if n == 0 else [0.0, 0.0, 1.0]}
        for n, text in reversed(list(enumerate(chunks)))  # not in page order
    ]
    items.append(
        {"chunkId": "prod", "sourceUrl": "https://www.jibunbank.co.jp/products/yen_deposit/",
         "text": "円定期預金", "embedding": [0.95, 0.312, 0.0]}
    )
    s = CosineSimilaritySearcher(_store_with(items))  # type: ignore[arg-type]
    hits = await s.search([1.0, 0.0, 0.0], top_k=2, today=_TODAY, campaign_query=True)
    assert [h.chunk_id for h in hits] == ["prod", "h#0"]


def _versioned_store(rows: list[tuple[str, str, str, dict[str, str], list[float]]]) -> object:
    """A store whose chunks carry ``pageVersion``/``pageChunks`` as stored."""
    store = type("S", (), {})()
    store.scan_all = AsyncMock(  # type: ignore[attr-defined]
        return_value=[
            {"chunkId": cid, "sourceUrl": url, "embedding": emb}
            for cid, url, _, _, emb in rows
        ]
    )
    texts = {cid: {"text": text, "title": "", **stamp} for cid, _, text, stamp, _ in rows}
    store.batch_get_texts = AsyncMock(  # type: ignore[attr-defined]
        side_effect=lambda ids: {cid: texts[cid] for cid in ids if cid in texts}
    )
    return store


def _two_fetches() -> tuple[list[str], list[str]]:
    """Chunks of an ended page and of its renewal, alike past the first chunk."""
    rest = "".join(f"{i:04d}" for i in range(250))
    old = _crawler_chunks(("2026年1月1日～2026年1月31日 " + "旧" * 1300)[:1300] + rest)
    new = _crawler_chunks(("2026年12月1日～2027年1月31日 " + "新" * 1300)[:1300] + rest)
    assert len(old) == len(new) == 2
    assert old[1] == new[1]  # the second chunk is the same in both fetches
    return old, new


_RENEWED = "https://www.jibunbank.co.jp/campaign/2026/renewed/"


def _renewed_rows(
    first: str, second: str, stamps: tuple[dict[str, str], dict[str, str]]
) -> list[tuple[str, str, str, dict[str, str], list[float]]]:
    return [
        ("h#0", _RENEWED, first, stamps[0], [1.0, 0.0, 0.0]),
        ("h#1", _RENEWED, second, stamps[1], [0.0, 1.0, 0.0]),
    ]


def _stamp(texts: list[str]) -> dict[str, str]:
    """The stamp the crawler puts on each chunk of a page of ``texts``."""
    from src.crawler.parser import ContentParser, page_version

    version = page_version([ContentParser().compute_hash(t) for t in texts])
    return {"pageVersion": version, "pageChunks": str(len(texts))}


def test_one_fetch_needs_one_version_that_matches_the_text() -> None:
    one = searcher_module._one_fetch
    a, b = ["x", "y"], ["x", "z"]
    sa, sb = _stamp(a), _stamp(b)
    assert one([{"text": t, **sa} for t in a])
    assert one([{"text": "x"}, {"text": "y"}])  # stored before versions: left to the join
    assert not one([{"text": "x", **sa}, {"text": "z", **sb}])
    assert not one([{"text": "x", **sa}, {"text": "y"}])  # one chunk restamped, one not yet
    # One version and count, but on text of another fetch (a stamp put on
    # chunk text an earlier run failed to replace).
    assert not one([{"text": "x", **sb}, {"text": "y", **sb}])
    assert not one([{"text": t, **sa, "pageChunks": "3"} for t in a])  # a chunk not yet stored
    assert not one([{"text": t, "pageVersion": "", "pageChunks": "2"} for t in a])


@pytest.mark.parametrize("case", ["two_versions", "count", "unstamped", "stamp_on_old_text"])
async def test_search_does_not_judge_a_page_mixing_two_fetches(case: str) -> None:
    # Mid-update, the ended fetch's first chunk sits beside the renewal's
    # second. They join without a seam, so only the versions tell them apart.
    old, new = _two_fetches()
    so, sn = _stamp(old), _stamp(new)
    stamps = {
        "two_versions": (so, sn),
        "count": ({**sn, "pageChunks": "3"}, {**sn, "pageChunks": "3"}),
        "unstamped": ({}, sn),
        "stamp_on_old_text": (sn, sn),
    }[case]
    assert searcher_module._join_page([("h#0", old[0]), ("h#1", new[1])]) is not None
    s = CosineSimilaritySearcher(
        _versioned_store(_renewed_rows(old[0], new[1], stamps))  # type: ignore[arg-type]
    )
    hits = await s.search([1.0, 0.0, 0.0], top_k=2, today=_TODAY)
    assert "h#0" in {h.chunk_id for h in hits}  # kept, not dropped as ended
    assert s._page_expired == {}  # and nothing cached


async def test_search_judges_a_page_whose_chunks_come_from_one_fetch() -> None:
    old, new = _two_fetches()
    one = _stamp(old)
    s = CosineSimilaritySearcher(
        _versioned_store(_renewed_rows(old[0], old[1], (one, one)))  # type: ignore[arg-type]
    )
    hits = await s.search([1.0, 0.0, 0.0], top_k=2, today=_TODAY)
    assert hits == []
    assert s._page_expired == {_RENEWED: True}

    renewed = _stamp(new)
    s = CosineSimilaritySearcher(
        _versioned_store(_renewed_rows(new[0], new[1], (renewed, renewed)))  # type: ignore[arg-type]
    )
    hits = await s.search([1.0, 0.0, 0.0], top_k=2, today=_TODAY, campaign_query=True)
    assert "h#0" in {h.chunk_id for h in hits}
    assert s._page_running == {_RENEWED: True}
