#!/usr/bin/env python
"""Grade the chat's next answer in fixed multi-turn cases (``conversation_set.json``).

Each case fixes the earlier turns and runs the chat's answer step as app.py does
it (condense, retrieve, keep references at or above MIN_HIT_SCORE, answer with
the web chat's options, asking back not allowed so the answer itself is graded).
Two results per run:

  search: a gold page is among the usable hits
  answer: the judge (Sonnet, who sees the gold pages) finds every ``must`` said
          and no ``must_not`` claimed

Each case runs ``--repeat`` times, since the answer varies from run to run.
Read-only against dev: Bedrock calls and vector store reads, no writes.

    export VECTOR_STORE_TABLE_NAME=au-jibun-bank-dev-vector-store
    export CRAWL_CONTENT_BUCKET=au-jibun-bank-dev-crawl-content-568115736711
    export AWS_REGION=ap-northeast-1
    uv run python scripts/rag_eval/conversation_eval.py --repeat 3 --out /tmp/conv.json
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

from src.common.bedrock_client import ANSWER_MODEL_ID, BedrockClient
from src.rag_handler.handler import MIN_HIT_SCORE, TOP_K
from src.vector_store.searcher import CosineSimilaritySearcher, is_campaign_query
from src.vector_store.store import VectorStore
from src.vector_store.vector_cache_store import VectorCacheS3Store

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))  # answer_eval sits beside this file
from answer_eval import (  # noqa: E402
    CHAT_ANSWER_MAX_TOKENS,
    HISTORY_TURNS,
    _invoke_text,
    _judge_context,
    _references,
)
from retrieval_eval import _same_page  # noqa: E402

_JUDGE = """あなたは銀行のカスタマーサポート回答の採点者です.
正解の根拠ページ(回答者には見えていない)と照らして, 最終回答を採点してください.

# 会話
{conversation}

# 最終回答
{answer}

# 正解の根拠ページ
{gold}

# 確認項目
must(すべて満たすこと):
{must}
must_not(1つも当てはまらないこと):
{must_not}

各項目について, 回答が満たすか・当てはまるかを判定し, 次の JSON だけを返してください.
must_not は当てはまったら true.
{{"must": [true/false, ...], "must_not": [true/false, ...], "reason": "日本語で1文"}}
"""


def _numbered(items: list[str]) -> str:
    return "\n".join(f"{i + 1}. {s}" for i, s in enumerate(items)) or "(なし)"


def _grade(client: Any, case: dict[str, Any], answer: str, gold: dict[str, str]) -> dict[str, Any]:
    prompt = _JUDGE.format(
        conversation="\n".join([*case["history"], f"顧客: {case['message']}"]),
        answer=answer,
        gold="\n\n".join(f"[{u}]\n{t}" for u, t in gold.items()) or "(取得できず)",
        must=_numbered(case["must"]),
        must_not=_numbered(case["must_not"]),
    )
    for _ in range(3):
        text = _invoke_text(client, ANSWER_MODEL_ID, prompt, 400)
        try:
            data = json.loads(text[text.find("{") : text.rfind("}") + 1])
        except ValueError:
            continue
        must, must_not = data.get("must"), data.get("must_not")
        if (
            isinstance(must, list)
            and isinstance(must_not, list)
            and len(must) == len(case["must"])
            and len(must_not) == len(case["must_not"])
            and all(isinstance(v, bool) for v in must + must_not)
            and isinstance(data.get("reason", ""), str)
        ):
            data["ok"] = all(must) and not any(must_not)
            return data
    return {"ok": False, "error": "judge returned no usable JSON"}


async def _run(
    bedrock: BedrockClient, searcher: CosineSimilaritySearcher, case: dict[str, Any]
) -> dict[str, Any]:
    history_text = "\n".join(case["history"][-HISTORY_TURNS:])
    query = await bedrock.condense_query(case["message"], history_text)
    hits = await searcher.search(
        await bedrock.embed(query), top_k=TOP_K, campaign_query=is_campaign_query(query)
    )
    usable = [h for h in hits if h.score >= MIN_HIT_SCORE]
    found = any(_same_page(h.source_url, g) for h in usable for g in case["gold"])
    row: dict[str, Any] = {
        "query": query,
        "hits": [[round(h.score, 3), h.source_url] for h in usable],
        "search_ok": found,
    }
    if not usable:
        return row | {"answer": "(fallback)"}
    chunks = [{"text": h.text, "source_url": h.source_url, "title": h.title or ""} for h in usable]
    parts = [
        d
        async for d in bedrock.generate_answer_stream(
            case["message"],
            chunks,
            history_text,
            max_tokens=CHAT_ANSWER_MAX_TOKENS,
            escalation_hint=True,
            no_questions=True,
            cite_sources=True,
        )
    ]
    return row | {"answer": "".join(parts), "context": _judge_context(chunks)}


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--set", type=Path, default=HERE / "conversation_set.json")
    ap.add_argument("--repeat", type=int, default=3)
    ap.add_argument("--only", help="comma-separated case ids")
    ap.add_argument("--out", type=Path)
    args = ap.parse_args()

    cases = json.loads(args.set.read_text())["cases"]
    if args.only:
        keep = set(args.only.split(","))
        cases = [c for c in cases if c["id"] in keep]
    bedrock = BedrockClient()
    searcher = CosineSimilaritySearcher(
        VectorStore(), VectorCacheS3Store(bucket=os.environ["CRAWL_CONTENT_BUCKET"])
    )
    await searcher.ensure_cache_loaded()
    judge = boto3.client("bedrock-runtime")
    gold = _references({g for c in cases for g in c["gold"]})

    rows: list[dict[str, Any]] = []
    for case in cases:
        case_gold = {g: gold.get(g, "") for g in case["gold"]}
        for n in range(args.repeat):
            row = await _run(bedrock, searcher, case)
            if row["answer"] != "(fallback)":
                row |= await asyncio.to_thread(_grade, judge, case, row["answer"], case_gold)
            else:
                row["ok"] = False
            rows.append({"id": case["id"], "run": n} | row)
            print(
                f"{case['id']:<24} run{n} search={'ok ' if row['search_ok'] else 'NG '}"
                f"answer={'ok' if row.get('ok') else 'NG'}  {row.get('reason', '')[:90]}",
                flush=True,
            )

    total = len(rows)
    print(
        f"\nsearch ok {sum(r['search_ok'] for r in rows)}/{total}  "
        f"answer ok {sum(bool(r.get('ok')) for r in rows)}/{total}"
    )
    if args.out:
        args.out.write_text(json.dumps(rows, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    asyncio.run(main())
