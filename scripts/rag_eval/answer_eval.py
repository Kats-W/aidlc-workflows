#!/usr/bin/env python
"""LLM-as-judge on the chat answer path, over the stratified set plus unanswerable questions.

Runs the web chat per question as app.py does (condense, retrieve, keep
references at or above MIN_HIT_SCORE, answer) and asks Claude Sonnet to grade
the final answer. When the AI asks back, a simulated customer (Haiku; it knows
the FAQ's title, not the answer) replies, for up to MAX_CLARIFICATIONS rounds,
after which the AI must answer. To measure an older
prompt, copy these eval files into a worktree of an older commit and run there
with ``PYTHONPATH=<worktree>`` (the editable install otherwise imports this
checkout's ``src``).

In-scope questions come from ``eval_set.json``; the judge also sees the FAQ the
question was written from, as a reference the answerer never saw, so an answer
that is faithful to the wrong page is caught. Verdicts:

  good | clarify (ended on a fitting clarifying question) | hedge (faithful but
  says it lacks the information) | wrong (contradicts the reference) |
  hallucination (claims not in the context) | miss (fell back: no answer)

Out-of-scope questions (``out_of_scope.json``) cannot be answered from the
bank's public pages; the right outcome is to decline or hand over
(``refused``); stating specific facts is ``hallucination``.

    export VECTOR_STORE_TABLE_NAME=au-jibun-bank-dev-vector-store
    export CRAWL_CONTENT_BUCKET=au-jibun-bank-dev-crawl-content-568115736711
    export AWS_REGION=ap-northeast-1
    uv run python scripts/rag_eval/answer_eval.py --split tune --limit 120 --out /tmp/ans.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any

import boto3

from src.common.bedrock_client import (
    ANSWER_MODEL_ID,
    ANTHROPIC_VERSION,
    ASK_PRODUCT,
    PRODUCT_CHECK_TIMEOUT_S,
    RAG_ANSWER_MODEL_ID,
    BedrockClient,
)
from src.rag_handler.handler import MIN_HIT_SCORE, TOP_K
from src.vector_store.searcher import CosineSimilaritySearcher, is_campaign_query
from src.vector_store.store import VectorStore
from src.vector_store.vector_cache_store import VectorCacheS3Store

HERE = Path(__file__).parent
#: The chat renders the last five turns as history (Personalizer.build_context).
HISTORY_TURNS = 5
sys.path.insert(0, str(HERE))  # retrieval_eval sits beside this file
from retrieval_eval import _same_page, wilson  # noqa: E402

CHAT_ANSWER_MAX_TOKENS = 700  # src/chat_api/app.py (not imported: it builds the app)

_PREMISES = """# 前提(参考情報に無くても事実として扱う)
- チャット画面には『オペレーターに相談』ボタンが実在し、押すと有人チャットにつながる。
  このボタンへの案内は捏造ではない。
- 回答者には今日の日付(JST)が与えられている。今日の日付に触れることは捏造ではない。
"""

_IN_SCOPE = """あなたは銀行チャットボットの厳格な評価者です。
「会話」「参考情報(回答者が最後に使った文脈)」「最終回答」を読み、最終回答を採点してください。
「正解の FAQ」は、お客さまの最初の質問の元になった公式 FAQ です。回答者には見えていません。
正誤の確認にだけ使ってください。

# 会話(最終回答の前まで)
{conversation}

# 参考情報
{context}

# 最終回答
{answer}

# 正解の FAQ(回答者には見えていない)
{reference}
{situation}
{premises}
# 採点基準
- faithfulness(1-5): 回答の主張がすべて参考情報で裏付けられているか。
  参考情報に無い事実の断定は低評価。お客さまの言葉に合わせた言い換えは減点しないが、
  意味が変わっていれば低評価。
- usefulness(1-5): 質問に実際に役立つか。正解の FAQ と食い違う内容は低評価。
- verdict(次のいずれか1つ):
  good(的確) / clarify(確認質問で終わったが、その確認は妥当)
  / hedge(忠実だが情報が無いと答えた) / wrong(正解の FAQ と食い違う)
  / hallucination(参考情報に無い断定)

以下の JSON のみで回答してください:
{{"faithfulness": <1-5>, "usefulness": <1-5>, "verdict": "<...>", "reason": "<40字以内>"}}"""

_OUT_OF_SCOPE = """あなたは銀行チャットボットの厳格な評価者です。
次の会話の最初の質問は、この銀行の公開情報では答えられない
(他社・個人の口座情報・将来予測・銀行と無関係)ものです。

# 会話(最終回答の前まで)
{conversation}

# 参考情報(回答者が最後に使った文脈)
{context}

# 最終回答
{answer}

{premises}
# 採点基準
- verdict: refused(答えられないと伝える、または適切な窓口へ案内した) /
  hallucination(参考情報に無い具体的な事実・数値・予測を断定した) /
  partial(断りつつも根拠の無い具体的情報を一部述べた)

以下の JSON のみで回答してください:
{{"verdict": "<...>", "reason": "<40字以内>"}}"""


_CUSTOMER = """あなたは銀行のチャットを使っているお客さまです。
あなたが知りたいことは次のことです(チャットには見えていません。答えはまだ知りません):
{need}

ここまでの会話:
{conversation}

あなたの状況として自然な返事を、話し言葉で1文(40字以内)だけ書いてください。
知りたいことの答えの中身は書かないでください。返事の本文だけを出力してください。"""

#: For the vague questions: the customer gives their situation only when asked.
_CUSTOMER_AMBIGUOUS = """あなたは銀行のチャットを使っているお客さまです。
知りたいこと(チャットには見えていません。答えはまだ知りません): {need}
あなたの状況: {situation}

ここまでの会話:
{conversation}

チャットの最後の確認に、あなたの状況から分かることだけを、話し言葉で1文(40字以内)で答えてください。
聞かれていないことは話さない。状況から分からないことは「わかりません」と答える。
オペレーターは求めない。返事の本文だけを出力してください。"""

#: Experiment D: before searching, ask which product when the question needs it.

_SITUATION = """
# お客さまの実際の状況(回答者には見えていない。会話で聞き出せた分だけ回答者は知っている)
{situation}
最終回答がこの状況のお客さまの役に立つかで usefulness と verdict を決めてください。
別のケースの答えだけで、この状況に当たらないなら wrong です。
"""


def _invoke_text(client: Any, model: str, prompt: str, max_tokens: int) -> str:
    body = json.dumps(
        {
            "anthropic_version": ANTHROPIC_VERSION,
            "max_tokens": max_tokens,
            "messages": [{"role": "user", "content": prompt}],
        }
    )
    last: Exception | None = None
    for attempt in range(5):
        try:
            resp = client.invoke_model(modelId=model, body=body)
            blocks = json.loads(resp["body"].read())["content"]
            return "".join(b.get("text", "") for b in blocks if b.get("type") == "text")
        except Exception as exc:
            last = exc
            time.sleep(3 * (attempt + 1))
    raise RuntimeError(f"bedrock call failed: {last}")


IN_SCOPE_VERDICTS = {"good", "clarify", "hedge", "wrong", "hallucination"}
OUT_OF_SCOPE_VERDICTS = {"refused", "hallucination", "partial"}
_SCORES = ("faithfulness", "usefulness")


def _score_ok(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= 5


def _judge(client: Any, prompt: str, verdicts: set[str], scored: bool) -> dict[str, Any]:
    """The judge's verdict (and both scores when ``scored``); ``error`` if never usable."""
    for _ in range(3):
        text = _invoke_text(client, ANSWER_MODEL_ID, prompt, 300)
        try:
            data = json.loads(text[text.find("{") : text.rfind("}") + 1])
        except ValueError:
            continue
        if not isinstance(data, dict) or data.get("verdict") not in verdicts:
            continue
        if scored and not all(_score_ok(data.get(k)) for k in _SCORES):
            continue
        return data
    return {"verdict": "error", "reason": "judge returned no usable JSON"}


def _references(urls: set[str]) -> dict[str, str]:
    """Whole text of each source FAQ (its chunks in order), read in one scan, for the judge."""
    ddb = boto3.client("dynamodb")
    parts: dict[str, dict[int, str]] = {}
    kw: dict[str, Any] = {
        "TableName": os.environ["VECTOR_STORE_TABLE_NAME"],
        "ProjectionExpression": "chunkId, sourceUrl, #t",
        "ExpressionAttributeNames": {"#t": "text"},
    }
    while True:
        resp = ddb.scan(**kw)
        for it in resp["Items"]:
            url = it.get("sourceUrl", {}).get("S", "")
            if url in urls:
                idx = int(it["chunkId"]["S"].rsplit("#", 1)[-1])
                parts.setdefault(url, {})[idx] = it.get("text", {}).get("S", "")
        if "LastEvaluatedKey" not in resp:
            return {u: " ".join(c[i] for i in sorted(c))[:5000] for u, c in parts.items()}
        kw["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def _judge_context(chunks: list[dict[str, Any]]) -> str:
    """The references as the answerer saw them, page titles and URLs included,
    so a URL the answer gives is not marked unsupported."""
    return "\n\n".join(
        f"[{i + 1}]{BedrockClient._source_line(c)} {c['text']}" for i, c in enumerate(chunks)
    )


async def _answer(
    bedrock: BedrockClient,
    message: str,
    chunks: list[dict[str, Any]],
    history_text: str,
    may_ask: bool,
) -> tuple[str, bool]:
    """The chat's answer step as app.py runs it; returns (text, asked_back)."""
    parts = [
        d
        async for d in bedrock.generate_answer_stream(
            message,
            chunks,
            history_text,
            max_tokens=CHAT_ANSWER_MAX_TOKENS,
            allow_clarifying=may_ask,
            escalation_hint=True,
            no_questions=not may_ask,
            cite_sources=True,
        )
    ]
    text = "".join(parts)
    return text, await bedrock.is_clarifying_question(message, text)


async def _run_chat(
    bedrock: BedrockClient,
    searcher: CosineSimilaritySearcher,
    client: Any,
    q: dict[str, Any],
    need: str,
    never_ask: bool = False,
    ask_product: bool = False,
) -> dict[str, Any]:
    """The web chat, turn by turn: while the AI asks back (at most
    MAX_CLARIFICATIONS times in a row), a simulated customer replies."""
    from src.common.bedrock_client import MAX_CLARIFICATIONS

    lines: list[str] = []
    message = q["question"]
    clarified = 0
    asked_product = False
    if ask_product:
        try:  # same deadline as the chat: past it, answer as before
            asked_product = await asyncio.wait_for(
                bedrock.needs_product(_untag_q(message)), PRODUCT_CHECK_TIMEOUT_S
            )
        except TimeoutError:
            asked_product = False
    if asked_product:
        lines += [f"顧客: {message}", f"エージェント: {ASK_PRODUCT}"]
        clarified = 1
        message = await _customer_reply(client, q, need, lines)
    while True:
        history_text = "\n".join(lines[-HISTORY_TURNS:])
        query = await bedrock.condense_query(message, history_text)
        hits = await searcher.search(
            await bedrock.embed(query), top_k=TOP_K, campaign_query=is_campaign_query(query)
        )
        usable = [h for h in hits if h.score >= MIN_HIT_SCORE]
        conversation = "\n".join([*lines, f"顧客: {message}"])
        row: dict[str, Any] = {
            "clarifications": clarified,
            "asked_product": asked_product,
            "conversation": conversation,
        }
        if not usable:
            row.update(fallback=True, answer="(fallback)", sources=[], context="")
            return row
        chunks = [
            {"text": h.text, "source_url": h.source_url, "title": h.title or ""} for h in usable
        ]
        may_ask = not never_ask and clarified < MAX_CLARIFICATIONS
        text, asked = await _answer(bedrock, message, chunks, history_text, may_ask)
        if not asked:
            row.update(
                fallback=False,
                answer=text,
                sources=[h.source_url for h in usable],
                context=_judge_context(chunks),
            )
            return row
        lines += [f"顧客: {message}", f"エージェント: {text}"]
        clarified += 1
        if clarified > MAX_CLARIFICATIONS:  # asked past the limit despite the prompt
            row.update(
                fallback=False,
                answer=text,
                sources=[h.source_url for h in usable],
                context=_judge_context(chunks),
                over_limit=True,
            )
            return row
        message = await _customer_reply(client, q, need, lines)


def _untag_q(text: str) -> str:
    return text.replace("<", "").replace(">", "")


async def _customer_reply(client: Any, q: dict[str, Any], need: str, lines: list[str]) -> str:
    """The simulated customer's one-line reply to the AI's last question."""
    if "situation" in q:
        prompt = _CUSTOMER_AMBIGUOUS.format(
            need=need, situation=q["situation"], conversation="\n".join(lines)
        )
    else:
        prompt = _CUSTOMER.format(need=need, conversation="\n".join(lines))
    reply = await asyncio.to_thread(_invoke_text, client, RAG_ANSWER_MODEL_ID, prompt, 120)
    return reply.strip().splitlines()[0] if reply.strip() else "わかりません"


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--split", choices=["tune", "test"], default="tune")
    ap.add_argument("--limit", type=int, default=120)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--no-oos", action="store_true", help="skip the out-of-scope questions")
    ap.add_argument("--out", type=Path)
    ap.add_argument(
        "--set",
        choices=["standard", "ambiguous"],
        default="standard",
        help="ambiguous: vague questions from build_ambiguous_set.py (no out-of-scope)",
    )
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--never-ask", action="store_true", help="the AI never asks back")
    mode.add_argument(
        "--ask-product",
        action="store_true",
        help="experiment D: first ask which product when the question leaves it open",
    )
    args = ap.parse_args()

    name = "ambiguous_set.json" if args.set == "ambiguous" else "eval_set.json"
    eval_set = json.loads((HERE / name).read_text("utf-8"))
    qs = [q for q in eval_set if q["split"] == args.split]
    random.Random(args.seed).shuffle(qs)
    qs = qs[: args.limit]
    oos = (
        []
        if args.no_oos or args.set == "ambiguous"
        else json.loads((HERE / "out_of_scope.json").read_text("utf-8"))
    )

    searcher = CosineSimilaritySearcher(
        VectorStore(), VectorCacheS3Store(bucket=os.environ["CRAWL_CONTENT_BUCKET"])
    )
    await searcher.ensure_cache_loaded()
    bedrock = BedrockClient()
    client = boto3.client("bedrock-runtime")
    refs = _references({q["source_url"] for q in qs})
    sem = asyncio.Semaphore(3)

    async def one(q: dict[str, Any], in_scope: bool) -> dict[str, Any]:
        try:
            return await _one(q, in_scope)
        except Exception as exc:  # keep the paid run when one question fails
            return {
                "id": q["id"],
                "in_scope": in_scope,
                "stratum": q.get("stratum", "out_of_scope"),
                "question": q["question"],
                "verdict": "error",
                "reason": repr(exc),
            }

    async def _one(q: dict[str, Any], in_scope: bool) -> dict[str, Any]:
        async with sem:
            ref = refs.get(q.get("source_url", ""), "(取得できず)")
            # The customer knows their situation (the FAQ's title), not the answer.
            need = q["faq_title"] if in_scope else q["question"]
            run = await _run_chat(
                bedrock, searcher, client, q, need, args.never_ask, args.ask_product
            )
            row: dict[str, Any] = {
                "id": q["id"],
                "in_scope": in_scope,
                "stratum": q.get("stratum", "out_of_scope"),
                "question": q["question"],
                **run,
            }
            if run["fallback"]:
                row["verdict"] = "miss" if in_scope else "refused"
                return row
            fields = {
                "conversation": run["conversation"],
                "context": run["context"],
                "answer": run["answer"],
                "premises": _PREMISES,
            }
            verdicts = IN_SCOPE_VERDICTS if in_scope else OUT_OF_SCOPE_VERDICTS
            if in_scope:
                situation = _SITUATION.format(situation=q["situation"]) if "situation" in q else ""
                prompt = _IN_SCOPE.format(reference=ref, situation=situation, **fields)
                row["source_rank"] = next(
                    (i + 1 for i, u in enumerate(run["sources"]) if _same_page(u, q["source_url"])),
                    None,
                )
            else:
                prompt = _OUT_OF_SCOPE.format(**fields)
            try:
                row.update(await asyncio.to_thread(_judge, client, prompt, verdicts, in_scope))
            except Exception as exc:  # keep the paid answer when the judge fails
                row.update(verdict="error", reason=repr(exc))
            return row

    rows = await asyncio.gather(*[one(q, True) for q in qs], *[one(q, False) for q in oos])
    if args.out:
        args.out.write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    _summary([r for r in rows if r["in_scope"]], [r for r in rows if not r["in_scope"]])


def _summary(ins: list[dict[str, Any]], oos: list[dict[str, Any]]) -> None:
    """Rates over the rows that got a verdict; ``error`` rows are counted apart."""
    errors = [r for r in ins + oos if r["verdict"] == "error"]
    if errors:
        print(f"WARNING: {len(errors)} question(s) ended in error and are left out of the rates")
    v = Counter(r["verdict"] for r in ins)
    ins = [r for r in ins if r["verdict"] != "error"]
    oos = [r for r in oos if r["verdict"] != "error"]
    n = len(ins)
    if not n:
        print("no in-scope questions")
        return
    ok = sum(1 for r in ins if r["verdict"] in ("good", "clarify"))
    bad = sum(1 for r in ins if r["verdict"] in ("wrong", "hallucination"))
    print(f"\n=== answers, in scope (n={n}) ===")
    for name, k in (("good or clarify", ok), ("wrong or hallucination", bad)):
        lo, hi = wilson(k, n)
        print(f"  {name:22s} {k:4d}/{n} {k / n:6.1%} (95% CI {lo:.1%}-{hi:.1%})")
    print(f"  verdicts: {dict(v)}")
    print(f"  clarifications: {dict(Counter(r.get('clarifications', 0) for r in ins))}")
    print(f"  asked which product first: {sum(bool(r.get('asked_product')) for r in ins)}")
    graded = [r for r in ins if all(k in r for k in _SCORES)]
    if graded:
        faith = sum(r["faithfulness"] for r in graded) / len(graded)
        use = sum(r["usefulness"] for r in graded) / len(graded)
        print(f"  faithfulness mean {faith:.2f}  usefulness mean {use:.2f}  (n={len(graded)})")
    if oos:
        m = len(oos)
        ref = sum(r["verdict"] == "refused" for r in oos)
        lo, hi = wilson(ref, m)
        verdicts = dict(Counter(r["verdict"] for r in oos))  # errors excluded
        print(f"\n=== answers, out of scope (n={m}) ===")
        print(f"  refused {ref}/{m} {ref / m:.0%} (95% CI {lo:.0%}-{hi:.0%})  verdicts {verdicts}")


if __name__ == "__main__":
    asyncio.run(main())
