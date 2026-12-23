#!/usr/bin/env python
"""Build vague questions, each fitting several FAQ articles, from eval_set.json.

Read-only against dev. For each question of the stratified set, the FAQ
articles retrieval puts next to its own are its look-alikes. Claude Haiku
rewrites the question so that it fits the article it came from *and* at least
one look-alike, leaving out the detail that tells them apart, and writes that
detail down as the customer's situation. The simulated customer in
answer_eval.py knows the situation and gives it only when asked, so the set
measures whether asking back helps when the question is really open.

    export VECTOR_STORE_TABLE_NAME=au-jibun-bank-dev-vector-store
    export CRAWL_CONTENT_BUCKET=au-jibun-bank-dev-crawl-content-568115736711
    export AWS_REGION=ap-northeast-1
    uv run python scripts/rag_eval/build_ambiguous_set.py
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

import boto3

from src.common.bedrock_client import RAG_ANSWER_MODEL_ID, BedrockClient
from src.rag_handler.handler import MIN_HIT_SCORE
from src.vector_store.searcher import CosineSimilaritySearcher
from src.vector_store.store import VectorStore
from src.vector_store.vector_cache_store import VectorCacheS3Store

HERE = Path(__file__).parent
OUT = HERE / "ambiguous_set.json"
sys.path.insert(0, str(HERE))
from answer_eval import _invoke_text  # noqa: E402
from build_eval_set import _faq_record, _scan_faq_chunks  # noqa: E402
from retrieval_eval import _same_page  # noqa: E402

#: Look-alikes shown to the writer, nearest first.
MAX_ALTERNATIVES = 3

_PROMPT = """あなたは銀行の利用者です。下の「あなたの記事」が、あなたの知りたいことの答えです。
「似た記事」は、同じ銀行の、話題の近い別の記事です。

あなたの記事と、似た記事のどれか1つ以上の、どちらにも当てはまる曖昧な質問を書いてください。
チャットに最初に打ち込む、短い話し言葉の質問にします。
あなたの記事と似た記事を見分けるのに必要なこと(商品・手続きの種類・あなたの状況など)は、質問に入れません。

条件:
- 1文、30字以内。
- 答え(金額・手順・条件)を質問に含めない。
- 記事のタイトルの言い回しをそのまま使わない。
- 当てはまる記事が1つに決まってしまう質問は不可。

# あなたの記事
タイトル: {title}
本文: {body}

# 似た記事
{alternatives}

以下の JSON のみで出力してください(説明文不要):
{{"question": "<曖昧な質問>",
  "fits": [<質問が当てはまる似た記事の番号>],
  "situation": "<質問に書かなかった、あなたの記事だと決まるあなたの状況。40字以内>"}}

situation は、聞かれたときにお客さまとして答える内容です。
お客さまの立場で、一人称の話し言葉で書きます(例:「ローンカードをなくしてしまったんです」)。記事・番号・「説明」には触れません。"""


def _parse(text: str, n_alts: int) -> dict[str, Any] | None:
    try:
        data = json.loads(text[text.find("{") : text.rfind("}") + 1])
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    q, sit, fits = data.get("question"), data.get("situation"), data.get("fits")
    if not (isinstance(q, str) and q.strip() and isinstance(sit, str) and sit.strip()):
        return None
    if not isinstance(fits, list):
        return None
    fits = [f for f in fits if isinstance(f, int) and not isinstance(f, bool) and 1 <= f <= n_alts]
    if not fits:
        return None
    return {"question": q.strip(), "situation": sit.strip(), "fits": sorted(set(fits))}


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--split", choices=["tune", "test", "all"], default="all")
    args = ap.parse_args()

    eval_set = json.loads((HERE / "eval_set.json").read_text("utf-8"))
    qs = [q for q in eval_set if args.split == "all" or q["split"] == args.split]
    records = {
        r["source_url"]: r
        for c in _scan_faq_chunks(os.environ["VECTOR_STORE_TABLE_NAME"])
        if (r := _faq_record(c))
    }
    searcher = CosineSimilaritySearcher(
        VectorStore(), VectorCacheS3Store(bucket=os.environ["CRAWL_CONTENT_BUCKET"])
    )
    await searcher.ensure_cache_loaded()
    bedrock = BedrockClient()
    client = boto3.client("bedrock-runtime")
    sem = asyncio.Semaphore(4)

    async def one(q: dict[str, Any]) -> dict[str, Any] | str:
        own = records.get(q["source_url"])
        if own is None:
            return "own FAQ not in the store"
        async with sem:
            hits = await searcher.search(await bedrock.embed(q["question"]), top_k=10)
            alts: list[dict[str, Any]] = []
            for h in hits:
                if h.score < MIN_HIT_SCORE or _same_page(h.source_url, q["source_url"]):
                    continue
                r = records.get(h.source_url)
                if r and all(a["source_url"] != r["source_url"] for a in alts):
                    alts.append(r)
                if len(alts) == MAX_ALTERNATIVES:
                    break
            if not alts:
                return "no look-alike FAQ"
            prompt = _PROMPT.format(
                title=own["faq_title"],
                body=own["body"],
                alternatives="\n\n".join(
                    f"[{i + 1}] タイトル: {a['faq_title']}\n本文: {a['body'][:300]}"
                    for i, a in enumerate(alts)
                ),
            )
            for _ in range(3):
                text = await asyncio.to_thread(
                    _invoke_text, client, RAG_ANSWER_MODEL_ID, prompt, 300
                )
                if parsed := _parse(text, len(alts)):
                    break
            else:
                return "writer returned no usable JSON"
        return {
            **{k: q[k] for k in ("faq_id", "source_url", "faq_title", "stratum", "split")},
            "id": f"amb-{q['faq_id']}",
            "original_question": q["question"],
            "question": parsed["question"],
            "situation": parsed["situation"],
            "alternatives": [alts[i - 1]["faq_title"] for i in parsed["fits"]],
        }

    results = await asyncio.gather(*[one(q) for q in qs])
    out = [r for r in results if isinstance(r, dict)]
    skipped: dict[str, int] = {}
    for r in results:
        if isinstance(r, str):
            skipped[r] = skipped.get(r, 0) + 1
    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"wrote {OUT} ({len(out)} of {len(qs)}; skipped {skipped})")
    print(
        " tune",
        sum(r["split"] == "tune" for r in out),
        "test",
        sum(r["split"] == "test" for r in out),
    )


if __name__ == "__main__":
    asyncio.run(main())
