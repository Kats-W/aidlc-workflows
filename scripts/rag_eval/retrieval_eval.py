#!/usr/bin/env python
"""Score retrieval against the stratified FAQ question set (no LLM calls but embeddings).

For each question in ``eval_set.json`` the FAQ it was written from is the known
answer page. Reports, with 95% Wilson intervals:

  - hit@1 / hit@5: the source FAQ is the first / among the top-5 results
  - usable@5: the source FAQ is in the top-5 *and* clears MIN_HIT_SCORE, so the
    answer step would actually see it
  - answered: any result clears MIN_HIT_SCORE (otherwise the chat falls back)
  - MRR over the top-5

Another FAQ can answer the same question, so hit rates are a lower bound on
"a right page was found"; answer_eval.py judges the answers themselves.

Caveats: the questions were written with the FAQ's title in view and often
reuse its wording (median 40% of the title's character bigrams), so hit rates
are optimistic against real customers' wording. Every category gets at least
one question, so small categories weigh more than their share of the FAQs.

    export VECTOR_STORE_TABLE_NAME=au-jibun-bank-dev-vector-store
    export CRAWL_CONTENT_BUCKET=au-jibun-bank-dev-crawl-content-568115736711
    export AWS_REGION=ap-northeast-1
    uv run python scripts/rag_eval/retrieval_eval.py --split tune --out /tmp/rows.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
from collections import defaultdict
from pathlib import Path
from typing import Any

from src.common.bedrock_client import BedrockClient
from src.rag_handler.handler import MIN_HIT_SCORE, TOP_K
from src.vector_store.searcher import CosineSimilaritySearcher, is_campaign_query
from src.vector_store.store import VectorStore
from src.vector_store.vector_cache_store import VectorCacheS3Store

EVAL_SET = Path(__file__).with_name("eval_set.json")


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """95% Wilson score interval for k successes out of n."""
    if n == 0:
        return (0.0, 0.0)
    p = k / n
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return (max(0.0, centre - half), min(1.0, centre + half))


def _same_page(a: str, b: str) -> bool:
    return a.split("://", 1)[-1].rstrip("/") == b.split("://", 1)[-1].rstrip("/")


def score_row(q: dict[str, Any], hits: list[Any], min_hit: float) -> dict[str, Any]:
    rank = next(
        (i + 1 for i, h in enumerate(hits) if _same_page(h.source_url, q["source_url"])), None
    )
    src_score = hits[rank - 1].score if rank else None
    return {
        "id": q["id"],
        "stratum": q["stratum"],
        "question": q["question"],
        "rank": rank,
        "source_score": src_score,
        "top_score": hits[0].score if hits else 0.0,
        "usable": bool(rank and src_score is not None and src_score >= min_hit),
        "answered": bool(hits and hits[0].score >= min_hit),
        "top": [{"url": h.source_url, "score": round(h.score, 3)} for h in hits],
    }


def summarise(rows: list[dict[str, Any]], label: str, min_hit: float) -> None:
    n = len(rows)
    print(f"\n=== retrieval ({label}, n={n}, min_hit={min_hit}) ===")
    metrics = {
        "hit@1": sum(r["rank"] == 1 for r in rows),
        "hit@5": sum(r["rank"] is not None for r in rows),
        "usable@5": sum(r["usable"] for r in rows),
        "answered": sum(r["answered"] for r in rows),
    }
    for name, k in metrics.items():
        lo, hi = wilson(k, n)
        print(f"  {name:9s} {k:4d}/{n}  {k / n:6.1%}  (95% CI {lo:.1%}-{hi:.1%})")
    mrr = sum(1 / r["rank"] for r in rows if r["rank"]) / n if n else 0.0
    print(f"  MRR@5     {mrr:.3f}")

    by: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        by[r["stratum"].split("/")[0]].append(r)
    print(f"\n  {'top-level category':24s}   n  hit@5  usable@5")
    for cat, rs in sorted(by.items(), key=lambda kv: -len(kv[1])):
        h5 = sum(r["rank"] is not None for r in rs)
        us = sum(r["usable"] for r in rs)
        print(f"  {cat:24s} {len(rs):3d} {h5 / len(rs):6.0%} {us / len(rs):8.0%}")


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--split", choices=["tune", "test", "all"], default="tune")
    ap.add_argument("--out", type=Path, help="write per-question rows as JSON")
    ap.add_argument("--min-hit", type=float, default=MIN_HIT_SCORE)
    args = ap.parse_args()

    qs = json.loads(EVAL_SET.read_text(encoding="utf-8"))
    if args.split != "all":
        qs = [q for q in qs if q["split"] == args.split]

    searcher = CosineSimilaritySearcher(
        VectorStore(), VectorCacheS3Store(bucket=os.environ["CRAWL_CONTENT_BUCKET"])
    )
    await searcher.ensure_cache_loaded()
    bedrock = BedrockClient()
    sem = asyncio.Semaphore(4)

    async def one(q: dict[str, Any]) -> list[Any]:
        async with sem:
            return await searcher.search(
                await bedrock.embed(q["question"]),
                top_k=TOP_K,
                campaign_query=is_campaign_query(q["question"]),
            )

    results = await asyncio.gather(*[one(q) for q in qs])
    rows = [score_row(q, hits, args.min_hit) for q, hits in zip(qs, results, strict=True)]
    summarise(rows, args.split, args.min_hit)
    if args.out:
        args.out.write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    asyncio.run(main())
