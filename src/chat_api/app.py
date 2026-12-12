"""FastAPI streaming chat app (U-08).

Reuses the RAG pipeline collaborators from the voice path
(:mod:`src.rag_handler.handler`) — mask → personalize → embed → search — and
streams the answer tokens with ``BedrockClient.generate_answer_stream`` over
Server-Sent Events. Unlike the Connect voice path there is no 6-second budget;
the web client simply renders tokens as they arrive.

Run locally::

    uvicorn src.chat_api.app:app --port 8080

Behind the Lambda Web Adapter the same ``app`` is served by uvicorn and exposed
on a Function URL in ``RESPONSE_STREAM`` mode.
"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

from aws_lambda_powertools import Logger
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from src.common.bedrock_client import BedrockClient
from src.common.errors import AppError, DynamoAccessError
from src.common.pii_masker import PiiMasker
from src.rag_handler.handler import (
    ANONYMOUS,
    MIN_HIT_SCORE,
    TOP_K,
)
from src.rag_handler.personalizer import Personalizer
from src.session_manager.history import ConversationTurn, HistoryRepository
from src.vector_store.searcher import CosineSimilaritySearcher
from src.vector_store.store import VectorStore
from src.vector_store.vector_cache_store import VectorCacheS3Store

logger = Logger()

#: Max answer tokens for the chat channel. Higher than the voice path's 400
#: (no 6s budget here) but still bounded so answers stay concise and fast.
CHAT_ANSWER_MAX_TOKENS: int = 700

#: No-hit fallback for the web chat: points to the 「オペレーターに相談」 button
#: (POST /escalate) as well as rephrasing.
CHAT_FALLBACK: str = (
    "申し訳ございません。ご質問に正確にお答えできる情報が見つかりませんでした。"
    "お手数ですが、表現を変えてもう一度お試しいただくか、"
    "画面の「オペレーターに相談」からオペレーターにおたずねください。"
)

#: Recent turns (user + assistant each count as one) summarized for the agent.
HANDOFF_HISTORY_TURNS: int = 10

#: Shared searcher (holds the in-memory / S3 vector cache). Built once at
#: startup so warm invocations skip the multi-hundred-MB cache load.
_searcher: CosineSimilaritySearcher | None = None


def _make_searcher() -> CosineSimilaritySearcher:
    bucket = os.environ.get("CRAWL_CONTENT_BUCKET")
    cache_store = VectorCacheS3Store(bucket=bucket) if bucket else None
    return CosineSimilaritySearcher(VectorStore(), cache_store)


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Warm the vector cache once when the worker starts."""
    global _searcher
    _searcher = _make_searcher()
    try:
        await _searcher.ensure_cache_loaded()
        logger.info("chat_api startup: vector cache loaded")
    except Exception:
        logger.exception("chat_api startup: vector cache warm failed")
    yield


# CORS is handled at the edge by the Lambda Function URL's own CORS config
# (see ChatStack). Adding FastAPI's CORSMiddleware too emits a *second*
# Access-Control-Allow-Origin header, which browsers reject ("Failed to fetch").
app = FastAPI(title="au Jibun Bank Chat API", lifespan=lifespan)


class ChatRequest(BaseModel):
    """A single chat turn from the web client."""

    message: str
    sessionId: str | None = None


class CancelEscalationRequest(BaseModel):
    """Stop a hand-off contact the browser could not join (or lost)."""

    contactId: str


class EscalateRequest(BaseModel):
    """A request to hand the chat over to a human agent.

    Deliberately carries no display name: letting the browser choose one would
    allow impersonation in front of the agent, so the server fixes it.
    """

    sessionId: str | None = None


def build_collaborators() -> tuple[PiiMasker, Personalizer, BedrockClient, HistoryRepository]:
    """Construct the per-request pipeline collaborators (patched out in tests)."""
    history = HistoryRepository()
    return PiiMasker(), Personalizer(history), BedrockClient(), history


def make_connect_client() -> Any:
    """Construct the boto3 Connect client (patched out in tests)."""
    import boto3

    return boto3.client("connect")


def _verify_key(x_demo_key: str | None = Header(default=None)) -> None:
    """Reject requests without the shared demo key, when one is configured.

    If ``DEMO_API_KEY`` is unset (local development) the check is skipped.
    """
    expected = os.environ.get("DEMO_API_KEY")
    if expected and x_demo_key != expected:
        raise HTTPException(status_code=401, detail="invalid demo key")


def _sse(event: str, data: Any) -> str:
    """Format one Server-Sent Event with a JSON ``data`` payload."""
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


async def _event_stream(message: str, session_id: str | None) -> AsyncIterator[str]:
    """Run the RAG pipeline and yield SSE frames: sources → token* → done."""
    masker, personalizer, bedrock, history = build_collaborators()
    searcher = _searcher if _searcher is not None else _make_searcher()
    customer_id = (session_id or ANONYMOUS).strip() or ANONYMOUS
    try:
        masked, _entities = await masker.mask(message)
        history_text = await personalizer.build_context(customer_id)
        # Rewrite terse follow-ups into a standalone query so multi-turn
        # drill-down (Phase ③) retrieves the right topic; no-op on the first turn.
        search_query = await bedrock.condense_query(masked, history_text)
        query_vec = await bedrock.embed(search_query)
        hits = await searcher.search(query_vec, top_k=TOP_K)

        usable = [h for h in hits if h.score >= MIN_HIT_SCORE]
        if not usable:
            yield _sse("sources", [])
            yield _sse("token", CHAT_FALLBACK)
            yield _sse("done", {"hit": False})
            return

        chunks = [{"text": h.text, "source_url": h.source_url} for h in usable]
        # Emit sources as {url, title} so the UI shows a human-readable page
        # title. Dedupe across http/https of the same page (prefer https) so a
        # page never appears twice.
        seen: dict[str, dict[str, str]] = {}
        for h in usable:
            if not h.source_url:
                continue
            key = h.source_url.split("://", 1)[-1].rstrip("/")
            cur = seen.get(key)
            if cur is None or (
                h.source_url.startswith("https") and not cur["url"].startswith("https")
            ):
                seen[key] = {"url": h.source_url, "title": h.title or ""}
        yield _sse("sources", list(seen.values()))

        parts: list[str] = []
        async for delta in bedrock.generate_answer_stream(
            masked,
            chunks,
            history_text,
            max_tokens=CHAT_ANSWER_MAX_TOKENS,
            allow_clarifying=True,
            escalation_hint=True,
        ):
            parts.append(delta)
            yield _sse("token", delta)

        answer = "".join(parts)
        now = datetime.now(UTC).isoformat()
        await history.append_turn(
            customer_id,
            ConversationTurn(
                role="user",
                text=masked,
                timestamp=now,
                contact_id=session_id or "",
                channel="chat",
            ),
        )
        await history.append_turn(
            customer_id,
            ConversationTurn(
                role="assistant",
                text=answer,
                timestamp=datetime.now(UTC).isoformat(),
                contact_id=session_id or "",
                channel="chat",
            ),
        )
        yield _sse("done", {"hit": True})
    except AppError as exc:
        logger.warning("chat pipeline failed", extra={"code": exc.code})
        yield _sse("error", {"code": exc.code, "message": "一時的なエラーが発生しました"})
    except Exception:
        logger.exception("chat pipeline crashed")
        yield _sse("error", {"message": "内部エラーが発生しました"})


@app.get("/health")
async def health() -> dict[str, Any]:
    """Readiness probe used by the Lambda Web Adapter."""
    return {"status": "ok", "cacheReady": _searcher is not None}


@app.post("/chat")
async def chat(req: ChatRequest, _: None = Depends(_verify_key)) -> StreamingResponse:
    """Stream a RAG answer for ``req.message`` as Server-Sent Events."""
    message = (req.message or "").strip()
    if not message:
        raise HTTPException(status_code=400, detail="message is required")
    return StreamingResponse(
        _event_stream(message, req.sessionId),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


#: Heads the hand-off message. The flow shows the attribute as-is (a bare
#: ``$.Attributes.handoffSummary`` reference), so the label is added here.
#: The summary is generated from what the customer typed, so it is marked as
#: such: it must not read as a verified fact (e.g. 「本人確認済み」).
HANDOFF_SUMMARY_HEADER = (
    "【AI チャットからの引き継ぎ内容】\n"
    "※お客さまの入力をもとに AI が要約。本人確認は未実施\n"
)

#: Upper bound on waiting for the summary: reaching a human comes first.
HANDOFF_SUMMARY_TIMEOUT_S: float = 4.0

#: Shown in place of the summary when there is no AI conversation to hand over.
NO_HANDOFF_SUMMARY = "AI チャットでのご相談内容はありません。"


async def _handoff_summary(session_id: str) -> str:
    """Summarize this session's AI chat for the agent; ``""`` if unavailable."""
    if not session_id:
        return ""
    _masker, personalizer, bedrock, _history = build_collaborators()
    try:
        history_text = await personalizer.build_context(
            session_id, limit=HANDOFF_HISTORY_TURNS
        )
    except DynamoAccessError:
        logger.warning("could not read chat history for hand-off", exc_info=True)
        return ""
    try:
        return await asyncio.wait_for(
            bedrock.summarize_for_handoff(history_text), HANDOFF_SUMMARY_TIMEOUT_S
        )
    except TimeoutError:
        logger.warning("hand-off summary timed out; continuing without it")
        return ""


@app.post("/escalate")
async def escalate(req: EscalateRequest, _: None = Depends(_verify_key)) -> dict[str, Any]:
    """Start a Connect chat contact routed to the human escalation queue (Q9).

    Calls ``connect:StartChatContact`` with the chat escalation flow and returns
    the participant credentials the browser needs to open its own
    ``CreateParticipantConnection`` websocket (the ConnectParticipant API is
    unsigned, so the client talks to Connect directly from there on).
    """
    instance_id = os.environ.get("CONNECT_INSTANCE_ID", "")
    flow_id = os.environ.get("CHAT_ESCALATION_FLOW_ID", "")
    if not instance_id or not flow_id:
        raise HTTPException(status_code=503, detail="escalation is not configured")

    display_name = "お客さま"
    session_id = (req.sessionId or "").strip()[:128]
    attributes = {"channel": "web-chat"}
    if session_id:
        # Lets the agent look up the prior AI conversation for this session.
        attributes["sessionId"] = session_id
    # The flow shows this to the agent (and the customer) as the first message,
    # so the customer does not have to repeat their request. Best-effort: a
    # history or Bedrock failure must not block reaching a human.
    summary = await _handoff_summary(session_id)
    attributes["handoffSummary"] = HANDOFF_SUMMARY_HEADER + (summary or NO_HANDOFF_SUMMARY)

    connect = make_connect_client()

    def _start() -> dict[str, Any]:
        response: dict[str, Any] = connect.start_chat_contact(
            InstanceId=instance_id,
            ContactFlowId=flow_id,
            ParticipantDetails={"DisplayName": display_name},
            Attributes=attributes,
            SupportedMessagingContentTypes=["text/plain"],
        )
        return response

    try:
        resp = await asyncio.to_thread(_start)
    except (ClientError, BotoCoreError):
        logger.exception("StartChatContact failed")
        raise HTTPException(status_code=502, detail="failed to reach an operator") from None

    token = str(resp.get("ParticipantToken") or "")
    if not token:
        logger.error("StartChatContact returned no ParticipantToken")
        raise HTTPException(status_code=502, detail="failed to reach an operator")

    logger.info("escalated to human chat", extra={"contact_id": resp.get("ContactId", "")})
    return {
        "contactId": resp.get("ContactId", ""),
        "participantId": resp.get("ParticipantId", ""),
        "participantToken": token,
        # The browser builds the ConnectParticipant endpoint from this region.
        "region": os.environ.get("AWS_REGION", "ap-northeast-1"),
    }


@app.post("/escalate/cancel")
async def cancel_escalation(
    req: CancelEscalationRequest, _: None = Depends(_verify_key)
) -> dict[str, Any]:
    """Stop a chat contact started by ``/escalate`` (``connect:StopContact``).

    The browser calls this when it cannot set up or keep the participant
    connection, so no customer-less chat waits in the agents' queue. The
    contact id is an unguessable id only the browser that escalated holds.
    """
    instance_id = os.environ.get("CONNECT_INSTANCE_ID", "")
    contact_id = req.contactId.strip()
    if not instance_id:
        raise HTTPException(status_code=503, detail="escalation is not configured")
    if not contact_id or len(contact_id) > 256:
        raise HTTPException(status_code=422, detail="invalid contactId")

    connect = make_connect_client()

    def _stop() -> None:
        connect.stop_contact(ContactId=contact_id, InstanceId=instance_id)

    try:
        await asyncio.to_thread(_stop)
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code", "")
        # Already ended (agent or customer left, or it timed out): nothing to do.
        if code in {"ContactNotFoundException", "ResourceNotFoundException"}:
            return {"stopped": False}
        logger.exception("StopContact failed")
        raise HTTPException(status_code=502, detail="failed to stop the chat") from None
    except BotoCoreError:
        logger.exception("StopContact failed")
        raise HTTPException(status_code=502, detail="failed to stop the chat") from None
    logger.info("stopped escalation contact", extra={"contact_id": contact_id})
    return {"stopped": True}
