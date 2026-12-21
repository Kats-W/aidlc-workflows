#!/usr/bin/env python
"""Build a stratified evaluation set of customer-style questions from FAQ pages.

Read-only against dev. Samples FAQ articles from the vector store, stratified
by their help-site category, and asks Claude Haiku to write the question a
customer would type *before* reading the article (the need, in their own
words, not the FAQ's title or its answer). Each question keeps the FAQ it came
from, so retrieval can be scored against a known answer page.

The set is split, by a stable hash of the FAQ id, into ``tune`` (for choosing
thresholds and weights) and ``test`` (for the final check only).

    export VECTOR_STORE_TABLE_NAME=au-jibun-bank-dev-vector-store
    export AWS_REGION=ap-northeast-1
    uv run python scripts/rag_eval/build_eval_set.py --n 400
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import re
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

import boto3

from src.common.bedrock_client import ANTHROPIC_VERSION, RAG_ANSWER_MODEL_ID

OUT = Path(__file__).with_name("eval_set.json")
FAQ_HOST = "help.jibunbank.co.jp"
_ID_RE = re.compile(r"[?&]id=([0-9]+)")
# "... よくあるご質問 商品 外貨預金 外貨自動積立 内容参照 ID:1345 (full-width colon) 本文 ..."
_CRUMB_RE = re.compile(r"よくあるご質問\s+(.+?)\s+内容参照\s+ID[\uff1a:]\s*[0-9]+\s*(.*)", re.S)

_PROMPT = """あなたは銀行の利用者です。以下は銀行の FAQ 記事です。
この記事を「まだ読んでいない」利用者が、チャットに打ち込みそうな質問を、記事ごとに1つずつ書いてください。

条件:
- 記事のタイトルの言い回しをそのまま使わない。自分の状況や困りごととして、話し言葉で書く。
- 答え(金額・手順・条件)を質問に含めない。
- 1文、60字以内。
- 記事に固有の商品名やサービス名は、利用者が知っていそうなら使ってよい。

# 記事
{articles}

以下の JSON 配列のみで出力してください(説明文不要)。順番と件数は記事と同じにしてください:
[{{"no": 1, "question": "..."}}, ...]"""


def _scan_faq_chunks(table: str) -> list[dict[str, Any]]:
    ddb = boto3.client("dynamodb", region_name=os.environ.get("AWS_REGION", "ap-northeast-1"))
    out: list[dict[str, Any]] = []
    kw: dict[str, Any] = {
        "TableName": table,
        "ProjectionExpression": "chunkId, sourceUrl, title, #t",
        "ExpressionAttributeNames": {"#t": "text"},
    }
    while True:
        resp = ddb.scan(**kw)
        for it in resp["Items"]:
            url = it.get("sourceUrl", {}).get("S", "")
            if FAQ_HOST in url and it["chunkId"]["S"].endswith("#0"):
                out.append(
                    {
                        "url": url,
                        "title": it.get("title", {}).get("S", ""),
                        "text": it.get("text", {}).get("S", ""),
                    }
                )
        if "LastEvaluatedKey" not in resp:
            return out
        kw["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def _faq_record(chunk: dict[str, Any]) -> dict[str, Any] | None:
    m_id = _ID_RE.search(chunk["url"])
    m = _CRUMB_RE.search(chunk["text"])
    if not m_id or not m:
        return None
    crumbs = m.group(1).split()
    # "商品 外貨預金 ..." -> "商品/外貨預金"; other top levels keep one more level too.
    stratum = "/".join(crumbs[:2]) if len(crumbs) >= 2 else crumbs[0]
    # Drop the survey prompt and page footer that follow every answer.
    body = m.group(2).split("この回答は参考になりましたか")[0].strip()
    if len(body) < 30:
        return None
    return {
        "faq_id": m_id.group(1),
        "source_url": chunk["url"],
        "faq_title": chunk["title"].split("|")[0].strip(),
        "stratum": stratum,
        "body": body[:600],
    }


def _stratified(records: list[dict[str, Any]], n: int, seed: int) -> list[dict[str, Any]]:
    by: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in records:
        by[r["stratum"]].append(r)
    rng = random.Random(seed)
    total = len(records)
    picked: list[dict[str, Any]] = []
    for stratum in sorted(by):
        group = sorted(by[stratum], key=lambda r: int(r["faq_id"]))
        k = max(1, round(n * len(group) / total))
        picked += rng.sample(group, min(k, len(group)))
    rng.shuffle(picked)
    return picked[:n]


def _split(faq_id: str) -> str:
    return "tune" if int(hashlib.sha256(faq_id.encode()).hexdigest(), 16) % 2 == 0 else "test"


def _generate(client: Any, batch: list[dict[str, Any]]) -> list[str]:
    articles = "\n\n".join(
        f"[{i + 1}] タイトル: {r['faq_title']}\n本文: {r['body']}" for i, r in enumerate(batch)
    )
    body = json.dumps(
        {
            "anthropic_version": ANTHROPIC_VERSION,
            "max_tokens": 2000,
            "temperature": 0.7,
            "messages": [{"role": "user", "content": _PROMPT.format(articles=articles)}],
        }
    )
    last: Exception | None = None
    for attempt in range(4):
        try:
            resp = client.invoke_model(modelId=RAG_ANSWER_MODEL_ID, body=body)
            blocks = json.loads(resp["body"].read())["content"]
            text = "".join(b.get("text", "") for b in blocks if b.get("type") == "text")
            items = json.loads(text[text.find("[") : text.rfind("]") + 1])
            qs = {int(x["no"]): str(x["question"]).strip() for x in items}
            if sorted(qs) != list(range(1, len(batch) + 1)):
                raise ValueError(f"expected {len(batch)} questions, got {sorted(qs)}")
            return [qs[i + 1] for i in range(len(batch))]
        except Exception as exc:
            last = exc
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"question generation failed: {last}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=400)
    ap.add_argument("--seed", type=int, default=20261221)
    ap.add_argument("--batch", type=int, default=10)
    args = ap.parse_args()

    chunks = _scan_faq_chunks(os.environ["VECTOR_STORE_TABLE_NAME"])
    records = [r for c in chunks if (r := _faq_record(c))]
    print(f"FAQ chunks {len(chunks)}, usable articles {len(records)}")
    sample = _stratified(records, args.n, args.seed)

    client = boto3.client("bedrock-runtime")
    out: list[dict[str, Any]] = []
    for i in range(0, len(sample), args.batch):
        batch = sample[i : i + args.batch]
        for r, q in zip(batch, _generate(client, batch), strict=True):
            out.append(
                {
                    "id": f"faq-{r['faq_id']}",
                    "faq_id": r["faq_id"],
                    "source_url": r["source_url"],
                    "faq_title": r["faq_title"],
                    "stratum": r["stratum"],
                    "split": _split(r["faq_id"]),
                    "question": q,
                }
            )
        print(f"  generated {len(out)}/{len(sample)}", flush=True)

    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    strata: dict[str, int] = defaultdict(int)
    for r in out:
        strata[r["stratum"]] += 1
    print(f"wrote {OUT} ({len(out)} questions; strata {len(strata)})")
    print(
        " tune",
        sum(r["split"] == "tune" for r in out),
        "test",
        sum(r["split"] == "test" for r in out),
    )


if __name__ == "__main__":
    main()
