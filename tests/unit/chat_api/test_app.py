"""Unit tests for the chat_api FastAPI streaming app (U-08)."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator
from typing import Any

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from fastapi.testclient import TestClient

import src.chat_api.app as app_module
from src.chat_api.app import app
from src.common.errors import BedrockError, DynamoAccessError
from src.session_manager.history import ConversationTurn
from src.vector_store.searcher import SearchHit

# --- fakes ------------------------------------------------------------------


class _FakeMasker:
    async def mask(self, text: str) -> tuple[str, list[Any]]:
        return text, []


class _FakePersonalizer:
    def __init__(self, history_text: str = "", error: Exception | None = None) -> None:
        self._history_text = history_text
        self._error = error
        self.calls: list[tuple[str, int]] = []

    async def build_context(self, customer_id: str, limit: int = 5) -> str:
        self.calls.append((customer_id, limit))
        if self._error is not None:
            raise self._error
        return self._history_text


class _FakeHistory:
    def __init__(self, recent: list[Any] | None = None, error: Exception | None = None) -> None:
        self.turns: list[Any] = []
        self._recent = recent or []
        self._error = error

    async def get_recent(self, customer_id: str, limit: int = 5) -> list[Any]:
        if self._error is not None:
            raise self._error
        return self._recent[:limit]

    async def append_turn(self, customer_id: str, turn: Any) -> None:
        self.turns.append((customer_id, turn))


class _FakeBedrock:
    def __init__(
        self, deltas: list[str], *, raise_mid: bool = False, clarifying: bool = False
    ) -> None:
        self._deltas = deltas
        self._clarifying = clarifying
        self.classified: list[str] = []
        self.classify_delay = 0.0
        self._raise_mid = raise_mid
        self.embedded: str | None = None
        self.summarized: list[str] = []
        self.allow_clarifying: bool | None = None
        self.product_open = False
        self.product_checked: list[str] = []
        self.product_delay = 0.0
        self.answered = False

    async def needs_product(self, question: str) -> bool:
        self.product_checked.append(question)
        if self.product_delay:
            await asyncio.sleep(self.product_delay)
        return self.product_open

    async def embed(self, text: str) -> list[float]:
        self.embedded = text
        return [0.1] * 1024

    async def is_clarifying_question(self, question: str, reply: str) -> bool:
        self.classified.append(reply)
        if self.classify_delay:
            await asyncio.sleep(self.classify_delay)
        return self._clarifying

    async def condense_query(self, message: str, history_text: str) -> str:
        # Emulate the real best-effort contract: rewrite only when there is
        # history to condense against, otherwise return the message unchanged.
        return f"{message}::condensed" if history_text.strip() else message

    async def summarize_for_handoff(self, history_text: str) -> str:
        self.summarized.append(history_text)
        return f"要約::{history_text}" if history_text.strip() else ""

    def sources_for(self, chunks: list[dict[str, Any]]) -> list[str]:
        seen: list[str] = []
        for c in chunks:
            url = str(c.get("source_url") or "")
            if url and url not in seen:
                seen.append(url)
        return seen

    async def generate_answer_stream(
        self,
        query: str,
        chunks: list[dict[str, Any]],
        history_text: str,
        max_tokens: int = 700,
        allow_clarifying: bool = False,
        escalation_hint: bool = False,
        no_questions: bool = False,
        cite_sources: bool = False,
    ) -> AsyncIterator[str]:
        self.answered = True
        self.cite_sources = cite_sources
        self.chunks = chunks
        self.allow_clarifying = allow_clarifying
        self.no_questions = no_questions
        self.escalation_hint = escalation_hint
        for d in self._deltas:
            yield d
        if self._raise_mid:
            raise BedrockError("stream broke")


class _FakeSearcher:
    def __init__(self, hits: list[SearchHit]) -> None:
        self._hits = hits
        self.campaign_queries: list[bool] = []

    async def ensure_cache_loaded(self) -> None:
        return None

    async def search(
        self, query_vec: list[float], top_k: int, campaign_query: bool = False
    ) -> list[SearchHit]:
        self.campaign_queries.append(campaign_query)
        return self._hits


def _hit(score: float, url: str = "https://jibun/loan") -> SearchHit:
    return SearchHit(
        chunk_id="c1", source_url=url, text="住宅ローンの金利情報", score=score,
        title="住宅ローン - じぶん銀行",
    )


def _install(
    monkeypatch: pytest.MonkeyPatch,
    *,
    hits: list[SearchHit],
    bedrock: _FakeBedrock,
    personalizer: _FakePersonalizer | None = None,
    history: _FakeHistory | None = None,
) -> _FakeHistory:
    history = history or _FakeHistory()
    searcher = _FakeSearcher(hits)
    personalizer = personalizer or _FakePersonalizer()
    monkeypatch.setattr(
        app_module,
        "build_collaborators",
        lambda: (_FakeMasker(), personalizer, bedrock, history),
    )
    # Patch both the global and its factory so the FastAPI lifespan (which runs
    # on TestClient __enter__ and rebuilds the searcher) keeps using the fake.
    monkeypatch.setattr(app_module, "_searcher", searcher)
    monkeypatch.setattr(app_module, "_make_searcher", lambda: searcher)
    return history


def _parse_sse(text: str) -> list[tuple[str, Any]]:
    """Parse raw SSE text into a list of (event, json-decoded-data)."""
    events: list[tuple[str, Any]] = []
    event = None
    for line in text.splitlines():
        if line.startswith("event: "):
            event = line[len("event: ") :]
        elif line.startswith("data: ") and event is not None:
            events.append((event, json.loads(line[len("data: ") :])))
            event = None
    return events


# --- tests ------------------------------------------------------------------


def test_chat_streams_sources_tokens_done(monkeypatch: pytest.MonkeyPatch) -> None:
    bedrock = _FakeBedrock(["住宅ローン", "の金利は", "変動と固定"])
    history = _install(monkeypatch, hits=[_hit(0.8)], bedrock=bedrock)

    with TestClient(app) as client:
        resp = client.post("/chat", json={"message": "金利を教えて", "sessionId": "s1"})

    assert resp.status_code == 200
    events = _parse_sse(resp.text)
    kinds = [e for e, _ in events]
    assert kinds[0] == "sources"
    assert kinds[-1] == "done"
    assert dict(events)["sources"] == [
        {"url": "https://jibun/loan", "title": "住宅ローン - じぶん銀行"}
    ]
    tokens = "".join(d for e, d in events if e == "token")
    assert tokens == "住宅ローンの金利は変動と固定"
    assert dict(events)["done"] == {"hit": True}
    # user + assistant turns persisted.
    assert len(history.turns) == 2


@pytest.mark.parametrize(
    ("message", "expected"),
    [("円預金のキャンペーンは", True), ("円預金の金利は", False)],
)
def test_chat_marks_campaign_questions_for_the_search(
    monkeypatch: pytest.MonkeyPatch, message: str, expected: bool
) -> None:
    searcher = _FakeSearcher([_hit(0.8)])
    _install(monkeypatch, hits=[], bedrock=_FakeBedrock(["ok"]))
    monkeypatch.setattr(app_module, "_searcher", searcher)
    monkeypatch.setattr(app_module, "_make_searcher", lambda: searcher)

    with TestClient(app) as client:
        client.post("/chat", json={"message": message, "sessionId": "s1"})

    assert searcher.campaign_queries == [expected]


def test_chat_condenses_followup_before_retrieval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # With prior history, the follow-up is condensed into a standalone query
    # before embedding (Phase ③ history-aware retrieval).
    bedrock = _FakeBedrock(["ok"])
    personalizer = _FakePersonalizer(history_text="顧客: 住宅ローンの金利は")
    _install(monkeypatch, hits=[_hit(0.8)], bedrock=bedrock, personalizer=personalizer)

    with TestClient(app) as client:
        client.post("/chat", json={"message": "変動金利で", "sessionId": "s1"})

    assert bedrock.embedded == "変動金利で::condensed"
    # The chat path lets the model ask a clarifying question and point
    # customers to the operator hand-off button.
    assert bedrock.allow_clarifying is True
    assert bedrock.escalation_hint is True
    # The page title and URL reach the model so it can name a page.
    assert bedrock.cite_sources is True
    assert {"source_url", "title"} <= set(bedrock.chunks[0])


def test_chat_first_turn_embeds_message_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # No history -> no condensing, the raw message is embedded.
    bedrock = _FakeBedrock(["ok"])
    _install(monkeypatch, hits=[_hit(0.8)], bedrock=bedrock)

    with TestClient(app) as client:
        client.post("/chat", json={"message": "住宅ローンの金利は", "sessionId": "s1"})

    assert bedrock.embedded == "住宅ローンの金利は"


def test_chat_no_usable_hits_returns_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    bedrock = _FakeBedrock(["unused"])
    _install(monkeypatch, hits=[_hit(0.1)], bedrock=bedrock)  # below MIN_HIT_SCORE

    with TestClient(app) as client:
        resp = client.post("/chat", json={"message": "未知の質問"})

    events = _parse_sse(resp.text)
    assert ("sources", []) in events
    assert dict(events)["done"] == {"hit": False}
    tokens = "".join(d for e, d in events if e == "token")
    assert "情報が見つかりませんでした" in tokens  # CHAT_FALLBACK
    assert "オペレーターに相談" in tokens


def test_chat_midstream_error_emits_error_event(monkeypatch: pytest.MonkeyPatch) -> None:
    bedrock = _FakeBedrock(["途中まで"], raise_mid=True)
    _install(monkeypatch, hits=[_hit(0.9)], bedrock=bedrock)

    with TestClient(app) as client:
        resp = client.post("/chat", json={"message": "金利"})

    kinds = [e for e, _ in _parse_sse(resp.text)]
    assert "error" in kinds


def test_chat_empty_message_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, hits=[_hit(0.9)], bedrock=_FakeBedrock([]))
    with TestClient(app) as client:
        resp = client.post("/chat", json={"message": "   "})
    assert resp.status_code == 400


def test_chat_requires_demo_key_when_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEMO_API_KEY", "secret")
    _install(monkeypatch, hits=[_hit(0.9)], bedrock=_FakeBedrock(["ok"]))
    with TestClient(app) as client:
        unauthorized = client.post("/chat", json={"message": "金利"})
        authorized = client.post(
            "/chat", json={"message": "金利"}, headers={"x-demo-key": "secret"}
        )
    assert unauthorized.status_code == 401
    assert authorized.status_code == 200


class _FakeVerifier:
    def __init__(self, valid: set[str]) -> None:
        self.valid = valid
        self.checked: list[str] = []

    def verify(self, token: str) -> bool:
        self.checked.append(token)
        return token in self.valid


def test_chat_lets_in_a_signed_in_user(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEMO_API_KEY", "secret")
    verifier = _FakeVerifier({"good"})
    monkeypatch.setattr(app_module, "make_token_verifier", lambda: verifier)
    _install(monkeypatch, hits=[_hit(0.9)], bedrock=_FakeBedrock(["ok"]))
    with TestClient(app) as client:
        good = client.post(
            "/chat", json={"message": "金利"}, headers={"authorization": "Bearer good"}
        )
        bad = client.post(
            "/chat", json={"message": "金利"}, headers={"authorization": "Bearer forged"}
        )
        no_scheme = client.post(
            "/chat", json={"message": "金利"}, headers={"authorization": "good"}
        )
        demo = client.post("/chat", json={"message": "金利"}, headers={"x-demo-key": "secret"})
        wrong_demo = client.post(
            "/chat", json={"message": "金利"}, headers={"x-demo-key": "secre"}
        )
    assert good.status_code == 200
    assert bad.status_code == 401
    assert no_scheme.status_code == 401
    assert demo.status_code == 200
    assert wrong_demo.status_code == 401
    assert verifier.checked == ["good", "forged"]


def test_chat_requires_sign_in_with_only_a_user_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DEMO_API_KEY", raising=False)
    monkeypatch.setattr(app_module, "make_token_verifier", lambda: _FakeVerifier({"good"}))
    _install(monkeypatch, hits=[_hit(0.9)], bedrock=_FakeBedrock(["ok"]))
    with TestClient(app) as client:
        anonymous = client.post("/chat", json={"message": "金利"})
        empty_key = client.post("/chat", json={"message": "金利"}, headers={"x-demo-key": ""})
        escalate = client.post("/escalate", json={"requestId": RID})
    assert anonymous.status_code == 401
    assert empty_key.status_code == 401
    assert escalate.status_code == 401


def test_unconfigured_api_is_closed_without_the_local_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CHAT_ALLOW_ANONYMOUS")
    _install(monkeypatch, hits=[_hit(0.9)], bedrock=_FakeBedrock(["ok"]))
    with TestClient(app) as client:
        resp = client.post("/chat", json={"message": "金利"})
    assert resp.status_code == 401


def test_half_configured_sign_in_closes_the_api(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app_module, "_token_verifier", None)
    monkeypatch.delenv("DEMO_API_KEY", raising=False)
    monkeypatch.setenv("CHAT_USER_POOL_ID", "ap-northeast-1_abc")
    monkeypatch.delenv("CHAT_USER_POOL_CLIENT_ID", raising=False)
    _install(monkeypatch, hits=[_hit(0.9)], bedrock=_FakeBedrock(["ok"]))
    with TestClient(app) as client:
        resp = client.post("/chat", json={"message": "金利"})
    assert resp.status_code == 401


def test_health_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, hits=[_hit(0.9)], bedrock=_FakeBedrock([]))
    with TestClient(app) as client:
        resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"


# --- /escalate ----------------------------------------------------------------

RID = "11111111-2222-4333-8444-555555555555"
RID_TAG = hashlib.sha256(RID.encode()).hexdigest()


class _FakeConnect:
    def __init__(
        self,
        *,
        error: Exception | None = None,
        response: dict[str, Any] | None = None,
        stop_error: Exception | None = None,
        attributes: dict[str, str] | None = None,
    ) -> None:
        self.calls: list[dict[str, Any]] = []
        self.stopped: list[dict[str, Any]] = []
        self._error = error
        self._stop_error = stop_error
        self._attributes = (
            attributes
            if attributes is not None
            else {"channel": "web-chat", "escalationRequestTag": RID_TAG}
        )
        self._response = response or {
            "ContactId": "contact-1",
            "ParticipantId": "participant-1",
            "ParticipantToken": "token-1",
        }

    def get_contact_attributes(self, **kwargs: Any) -> dict[str, Any]:
        assert set(kwargs) == {"InstanceId", "InitialContactId"}
        return {"Attributes": self._attributes}

    def stop_contact(self, **kwargs: Any) -> dict[str, Any]:
        self.stopped.append(kwargs)
        if self._stop_error is not None:
            raise self._stop_error
        return {}

    def start_chat_contact(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        if self._error is not None:
            raise self._error
        return self._response


def _install_escalation(
    monkeypatch: pytest.MonkeyPatch,
    connect: _FakeConnect,
    personalizer: _FakePersonalizer | None = None,
) -> _FakeBedrock:
    bedrock = _FakeBedrock([])
    _install(monkeypatch, hits=[_hit(0.9)], bedrock=bedrock, personalizer=personalizer)
    monkeypatch.setenv("CONNECT_INSTANCE_ID", "instance-1")
    monkeypatch.setenv("CHAT_ESCALATION_FLOW_ID", "flow-1")
    monkeypatch.setattr(app_module, "make_connect_client", lambda: connect)
    return bedrock


def test_escalate_starts_chat_contact(monkeypatch: pytest.MonkeyPatch) -> None:
    connect = _FakeConnect()
    _install_escalation(monkeypatch, connect)

    with TestClient(app) as client:
        resp = client.post("/escalate", json={"sessionId": "s1", "requestId": RID})

    assert resp.status_code == 200
    body = resp.json()
    assert body["participantToken"] == "token-1"
    assert body["contactId"] == "contact-1"
    assert body["region"]
    (call,) = connect.calls
    assert call["InstanceId"] == "instance-1"
    assert call["ContactFlowId"] == "flow-1"
    assert call["ParticipantDetails"] == {"DisplayName": "お客さま"}
    assert call["Attributes"]["sessionId"] == "s1"
    assert call["SupportedMessagingContentTypes"] == ["text/plain"]
    # Idempotent retry + cancel ownership both hang off the browser's requestId.
    assert call["ClientToken"] == RID
    assert call["Attributes"]["escalationRequestTag"] == RID_TAG
    assert RID not in call["Attributes"].values()  # the capability is not stored


def test_escalate_unconfigured_returns_503(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, hits=[_hit(0.9)], bedrock=_FakeBedrock([]))
    monkeypatch.delenv("CONNECT_INSTANCE_ID", raising=False)
    monkeypatch.delenv("CHAT_ESCALATION_FLOW_ID", raising=False)

    with TestClient(app) as client:
        resp = client.post("/escalate", json={"requestId": RID})

    assert resp.status_code == 503


def test_escalate_connect_error_returns_502(monkeypatch: pytest.MonkeyPatch) -> None:
    from botocore.exceptions import ClientError

    error = ClientError(
        {"Error": {"Code": "ResourceNotFoundException", "Message": "no flow"}},
        "StartChatContact",
    )
    _install_escalation(monkeypatch, _FakeConnect(error=error))

    with TestClient(app) as client:
        resp = client.post("/escalate", json={"requestId": RID})

    assert resp.status_code == 502


def test_escalate_botocore_error_returns_502(monkeypatch: pytest.MonkeyPatch) -> None:
    # Non-ClientError boto failures (endpoint/credentials) must not leak a 500.
    from botocore.exceptions import EndpointConnectionError

    error = EndpointConnectionError(endpoint_url="https://connect.example")
    _install_escalation(monkeypatch, _FakeConnect(error=error))

    with TestClient(app) as client:
        resp = client.post("/escalate", json={"requestId": RID})

    assert resp.status_code == 502


def test_escalate_missing_token_returns_502(monkeypatch: pytest.MonkeyPatch) -> None:
    connect = _FakeConnect(response={"ContactId": "contact-1"})
    _install_escalation(monkeypatch, connect)

    with TestClient(app) as client:
        resp = client.post("/escalate", json={"requestId": RID})

    assert resp.status_code == 502


def test_escalate_session_id_truncated_and_optional(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect = _FakeConnect()
    _install_escalation(monkeypatch, connect)

    with TestClient(app) as client:
        client.post("/escalate", json={"sessionId": "x" * 300, "requestId": RID})
        client.post("/escalate", json={"requestId": RID})

    long_call, empty_call = connect.calls
    assert long_call["Attributes"]["sessionId"] == "x" * 128
    assert "sessionId" not in empty_call["Attributes"]


def test_escalate_requires_demo_key_when_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_escalation(monkeypatch, _FakeConnect())
    monkeypatch.setenv("DEMO_API_KEY", "secret")

    with TestClient(app) as client:
        unauthorized = client.post("/escalate", json={"requestId": RID})
        authorized = client.post(
            "/escalate", json={"requestId": RID}, headers={"x-demo-key": "secret"}
        )

    assert unauthorized.status_code == 401
    assert authorized.status_code == 200


def test_escalate_hands_over_summary_of_session_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect = _FakeConnect()
    personalizer = _FakePersonalizer("顧客: 住所を変えたい\nエージェント: アプリで変更できます")
    bedrock = _install_escalation(monkeypatch, connect, personalizer)

    with TestClient(app) as client:
        resp = client.post("/escalate", json={"sessionId": "s1", "requestId": RID})

    assert resp.status_code == 200
    assert personalizer.calls == [("s1", app_module.HANDOFF_HISTORY_TURNS)]
    assert bedrock.summarized == ["顧客: 住所を変えたい\nエージェント: アプリで変更できます"]
    summary = connect.calls[0]["Attributes"]["handoffSummary"]
    assert summary.startswith(app_module.HANDOFF_SUMMARY_HEADER)
    assert "要約::顧客: 住所を変えたい" in summary


def test_escalate_without_history_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    connect = _FakeConnect()
    _install_escalation(monkeypatch, connect, _FakePersonalizer(""))

    with TestClient(app) as client:
        resp = client.post("/escalate", json={"sessionId": "s1", "requestId": RID})

    assert resp.status_code == 200
    summary = connect.calls[0]["Attributes"]["handoffSummary"]
    assert summary == app_module.HANDOFF_SUMMARY_HEADER + app_module.NO_HANDOFF_SUMMARY


def test_escalate_without_session_skips_history(monkeypatch: pytest.MonkeyPatch) -> None:
    connect = _FakeConnect()
    personalizer = _FakePersonalizer("顧客: 何か")
    bedrock = _install_escalation(monkeypatch, connect, personalizer)

    with TestClient(app) as client:
        resp = client.post("/escalate", json={"requestId": RID})

    assert resp.status_code == 200
    assert personalizer.calls == []
    assert bedrock.summarized == []
    attrs = connect.calls[0]["Attributes"]
    assert "sessionId" not in attrs
    assert attrs["handoffSummary"].endswith(app_module.NO_HANDOFF_SUMMARY)


def test_escalate_proceeds_when_history_read_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    connect = _FakeConnect()
    personalizer = _FakePersonalizer(error=DynamoAccessError("boom"))
    _install_escalation(monkeypatch, connect, personalizer)

    with TestClient(app) as client:
        resp = client.post("/escalate", json={"sessionId": "s1", "requestId": RID})

    assert resp.status_code == 200  # reaching a human must not depend on history
    assert connect.calls[0]["Attributes"]["handoffSummary"].endswith(
        app_module.NO_HANDOFF_SUMMARY
    )


def test_escalate_proceeds_when_history_read_has_botocore_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect = _FakeConnect()
    personalizer = _FakePersonalizer(
        error=EndpointConnectionError(endpoint_url="https://dynamodb")
    )
    _install_escalation(monkeypatch, connect, personalizer)

    with TestClient(app) as client:
        resp = client.post("/escalate", json={"sessionId": "s1", "requestId": RID})

    assert resp.status_code == 200
    assert connect.calls[0]["Attributes"]["handoffSummary"].endswith(
        app_module.NO_HANDOFF_SUMMARY
    )


@pytest.mark.parametrize("request_id", [None, "short", "x" * 65, "has space in it 123"])
def test_escalate_rejects_missing_or_malformed_request_id(
    monkeypatch: pytest.MonkeyPatch, request_id: str | None
) -> None:
    connect = _FakeConnect()
    _install_escalation(monkeypatch, connect)
    body = {} if request_id is None else {"requestId": request_id}

    with TestClient(app) as client:
        resp = client.post("/escalate", json=body)

    assert resp.status_code == 422
    assert connect.calls == []


def test_escalate_proceeds_when_summary_times_out(monkeypatch: pytest.MonkeyPatch) -> None:
    connect = _FakeConnect()
    bedrock = _install_escalation(monkeypatch, connect, _FakePersonalizer("顧客: 質問"))

    async def _slow(history_text: str) -> str:
        await asyncio.sleep(5)
        return "never"

    monkeypatch.setattr(bedrock, "summarize_for_handoff", _slow)
    monkeypatch.setattr(app_module, "HANDOFF_SUMMARY_TIMEOUT_S", 0.01)

    with TestClient(app) as client:
        resp = client.post("/escalate", json={"sessionId": "s1", "requestId": RID})

    assert resp.status_code == 200
    assert connect.calls[0]["Attributes"]["handoffSummary"].endswith(
        app_module.NO_HANDOFF_SUMMARY
    )


def test_cancel_escalation_stops_contact(monkeypatch: pytest.MonkeyPatch) -> None:
    connect = _FakeConnect()
    _install_escalation(monkeypatch, connect)

    with TestClient(app) as client:
        resp = client.post("/escalate/cancel", json={"contactId": "contact-1", "requestId": RID})

    assert resp.status_code == 200
    assert resp.json() == {"stopped": True}
    assert connect.stopped == [{"ContactId": "contact-1", "InstanceId": "instance-1"}]


def test_cancel_escalation_already_ended_is_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    connect = _FakeConnect(
        stop_error=ClientError(
            {"Error": {"Code": "ContactNotFoundException", "Message": "gone"}}, "StopContact"
        )
    )
    _install_escalation(monkeypatch, connect)

    with TestClient(app) as client:
        resp = client.post("/escalate/cancel", json={"contactId": "contact-1", "requestId": RID})

    assert resp.status_code == 200
    assert resp.json() == {"stopped": False}


def test_cancel_escalation_other_error_returns_502(monkeypatch: pytest.MonkeyPatch) -> None:
    connect = _FakeConnect(
        stop_error=ClientError(
            {"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "StopContact"
        )
    )
    _install_escalation(monkeypatch, connect)

    with TestClient(app) as client:
        resp = client.post("/escalate/cancel", json={"contactId": "contact-1", "requestId": RID})

    assert resp.status_code == 502


def test_cancel_escalation_rejects_blank_contact_id(monkeypatch: pytest.MonkeyPatch) -> None:
    connect = _FakeConnect()
    _install_escalation(monkeypatch, connect)

    with TestClient(app) as client:
        resp = client.post("/escalate/cancel", json={"contactId": "  ", "requestId": RID})

    assert resp.status_code == 422
    assert connect.stopped == []


def test_cancel_escalation_requires_demo_key(monkeypatch: pytest.MonkeyPatch) -> None:
    connect = _FakeConnect()
    _install_escalation(monkeypatch, connect)
    monkeypatch.setenv("DEMO_API_KEY", "secret")

    with TestClient(app) as client:
        resp = client.post("/escalate/cancel", json={"contactId": "contact-1", "requestId": RID})

    assert resp.status_code == 401
    assert connect.stopped == []


@pytest.mark.parametrize(
    "attributes",
    [
        {"channel": "web-chat", "escalationRequestTag": "0" * 64},
        {"channel": "web-chat", "escalationRequestId": RID},
        {"channel": "voice", "escalationRequestTag": RID_TAG},
        {},
    ],
)
def test_cancel_escalation_refuses_contact_not_started_by_caller(
    monkeypatch: pytest.MonkeyPatch, attributes: dict[str, str]
) -> None:
    connect = _FakeConnect(attributes=attributes)
    _install_escalation(monkeypatch, connect)

    with TestClient(app) as client:
        resp = client.post("/escalate/cancel", json={"contactId": "contact-1", "requestId": RID})

    assert resp.status_code == 200
    assert resp.json() == {"stopped": False}
    assert connect.stopped == []


# --- clarification limit ------------------------------------------------------


def _turn(role: str, kind: str = "") -> ConversationTurn:
    return ConversationTurn(role=role, text="t", timestamp="", contact_id="", channel="chat",
                            kind=kind)


def test_chat_clarifying_reply_is_saved_as_clarify(monkeypatch: pytest.MonkeyPatch) -> None:
    bedrock = _FakeBedrock(["どちらの", "カードですか?"], clarifying=True)
    history = _install(monkeypatch, hits=[_hit(0.9)], bedrock=bedrock)

    with TestClient(app) as client:
        resp = client.post("/chat", json={"message": "カードが壊れた", "sessionId": "s1"})

    events = _parse_sse(resp.text)
    tokens = "".join(d for e, d in events if e == "token")
    assert tokens == "どちらのカードですか?"
    assert dict(events)["done"] == {"hit": True}
    assert [(t.role, t.kind) for _, t in history.turns] == [("user", ""), ("assistant", "clarify")]
    assert bedrock.allow_clarifying is True
    assert bedrock.no_questions is False


def test_chat_stops_asking_back_after_the_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    # Newest first: two clarifying questions in a row.
    recent = [_turn("user"), _turn("assistant", "clarify"), _turn("user"),
              _turn("assistant", "clarify")]
    bedrock = _FakeBedrock(["答え"])
    _install(monkeypatch, hits=[_hit(0.9)], bedrock=bedrock, history=_FakeHistory(recent))

    with TestClient(app) as client:
        client.post("/chat", json={"message": "キャッシュカード", "sessionId": "s1"})

    assert bedrock.allow_clarifying is False
    assert bedrock.no_questions is True
    assert bedrock.classified == ["答え"]  # still checked: a question past the limit counts


def test_chat_one_clarification_so_far_may_still_ask(monkeypatch: pytest.MonkeyPatch) -> None:
    recent = [_turn("user"), _turn("assistant", "clarify"), _turn("user"), _turn("assistant")]
    bedrock = _FakeBedrock(["答え"])
    _install(monkeypatch, hits=[_hit(0.9)], bedrock=bedrock, history=_FakeHistory(recent))

    with TestClient(app) as client:
        client.post("/chat", json={"message": "キャッシュカード", "sessionId": "s1"})

    assert bedrock.allow_clarifying is True


def test_chat_history_read_failure_counts_no_clarifications(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bedrock = _FakeBedrock(["答え"])
    history = _FakeHistory(error=DynamoAccessError("down"))
    _install(monkeypatch, hits=[_hit(0.9)], bedrock=bedrock, history=history)

    with TestClient(app) as client:
        resp = client.post("/chat", json={"message": "金利", "sessionId": "s1"})

    assert dict(_parse_sse(resp.text))["done"] == {"hit": True}
    assert bedrock.allow_clarifying is True


def test_chat_fallback_is_saved_and_ends_a_run_of_clarifications(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bedrock = _FakeBedrock(["unused"])
    history = _install(monkeypatch, hits=[_hit(0.1)], bedrock=bedrock)

    with TestClient(app) as client:
        client.post("/chat", json={"message": "未知の質問", "sessionId": "s1"})

    assert [(t.role, t.kind) for _, t in history.turns] == [("user", ""), ("assistant", "fallback")]


def test_chat_answer_under_the_limit_is_checked_and_saved_as_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bedrock = _FakeBedrock(["変動金利は", "年0.5%です"])
    history = _install(monkeypatch, hits=[_hit(0.9)], bedrock=bedrock)

    with TestClient(app) as client:
        resp = client.post("/chat", json={"message": "金利", "sessionId": "s1"})

    assert dict(_parse_sse(resp.text))["done"] == {"hit": True}
    assert bedrock.classified == ["変動金利は年0.5%です"]
    assert [(t.role, t.kind) for _, t in history.turns] == [("user", ""), ("assistant", "")]


def test_chat_question_check_timeout_counts_as_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app_module, "CLARIFY_CHECK_TIMEOUT_S", 0.01)
    bedrock = _FakeBedrock(["どちらですか?"], clarifying=True)
    bedrock.classify_delay = 1.0
    history = _install(monkeypatch, hits=[_hit(0.9)], bedrock=bedrock)

    with TestClient(app) as client:
        resp = client.post("/chat", json={"message": "カード", "sessionId": "s1"})

    assert dict(_parse_sse(resp.text))["done"] == {"hit": True}
    assert history.turns[-1][1].kind == ""


def test_chat_anonymous_callers_are_not_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    recent = [_turn("user"), _turn("assistant", "clarify"), _turn("user"),
              _turn("assistant", "clarify")]
    bedrock = _FakeBedrock(["どちらですか?"], clarifying=True)
    _install(monkeypatch, hits=[_hit(0.9)], bedrock=bedrock, history=_FakeHistory(recent))

    with TestClient(app) as client:
        client.post("/chat", json={"message": "カード"})

    assert bedrock.allow_clarifying is True
    assert bedrock.classified == []


def test_chat_fallback_save_failure_still_ends_cleanly(monkeypatch: pytest.MonkeyPatch) -> None:
    class _BrokenHistory(_FakeHistory):
        async def append_turn(self, customer_id: str, turn: Any) -> None:
            raise DynamoAccessError("down")

    bedrock = _FakeBedrock(["unused"])
    _install(monkeypatch, hits=[_hit(0.1)], bedrock=bedrock, history=_BrokenHistory())

    with TestClient(app) as client:
        resp = client.post("/chat", json={"message": "未知の質問", "sessionId": "s1"})

    events = _parse_sse(resp.text)
    assert dict(events)["done"] == {"hit": False}
    assert "error" not in dict(events)


# --- asking which product first -------------------------------------------------


def test_chat_asks_which_product_when_the_question_names_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bedrock = _FakeBedrock(["unused"])
    bedrock.product_open = True
    history = _install(monkeypatch, hits=[_hit(0.9)], bedrock=bedrock)

    with TestClient(app) as client:
        resp = client.post("/chat", json={"message": "手数料って無料?", "sessionId": "s1"})

    events = _parse_sse(resp.text)
    assert "".join(d for e, d in events if e == "token") == app_module.ASK_PRODUCT
    assert dict(events)["sources"] == []
    assert dict(events)["done"] == {"hit": True}
    assert bedrock.product_checked == ["手数料って無料?"]
    assert bedrock.answered is False
    # Saved as a question asked back, so it counts toward the limit.
    assert [(t.role, t.kind) for _, t in history.turns] == [("user", ""), ("assistant", "clarify")]
    assert history.turns[1][1].text == app_module.ASK_PRODUCT


def test_chat_answers_when_the_question_names_a_product(monkeypatch: pytest.MonkeyPatch) -> None:
    bedrock = _FakeBedrock(["答え"])
    _install(monkeypatch, hits=[_hit(0.9)], bedrock=bedrock)

    with TestClient(app) as client:
        client.post("/chat", json={"message": "住宅ローンの手数料", "sessionId": "s1"})

    assert bedrock.product_checked == ["住宅ローンの手数料"]
    assert bedrock.answered is True


def test_chat_does_not_ask_for_the_product_after_asking_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recent = [_turn("user"), _turn("assistant", "clarify")]
    bedrock = _FakeBedrock(["答え"])
    bedrock.product_open = True
    _install(monkeypatch, hits=[_hit(0.9)], bedrock=bedrock, history=_FakeHistory(recent))

    with TestClient(app) as client:
        client.post("/chat", json={"message": "カードローンです", "sessionId": "s1"})

    assert bedrock.product_checked == []
    assert bedrock.answered is True


def test_chat_does_not_ask_anonymous_callers_for_the_product(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bedrock = _FakeBedrock(["答え"])
    bedrock.product_open = True
    _install(monkeypatch, hits=[_hit(0.9)], bedrock=bedrock)

    with TestClient(app) as client:
        client.post("/chat", json={"message": "手数料って無料?"})

    assert bedrock.product_checked == []
    assert bedrock.answered is True


def test_chat_checks_the_condensed_follow_up(monkeypatch: pytest.MonkeyPatch) -> None:
    personalizer = _FakePersonalizer("顧客: 住宅ローンの金利は?\nエージェント: 年0.5%です")
    bedrock = _FakeBedrock(["答え"])
    _install(monkeypatch, hits=[_hit(0.9)], bedrock=bedrock, personalizer=personalizer)

    with TestClient(app) as client:
        client.post("/chat", json={"message": "手数料は?", "sessionId": "s1"})

    assert bedrock.product_checked == ["手数料は?::condensed"]


def test_chat_product_check_timeout_answers_as_before(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app_module, "PRODUCT_CHECK_TIMEOUT_S", 0.01)
    bedrock = _FakeBedrock(["答え"])
    bedrock.product_open = True
    bedrock.product_delay = 1.0
    _install(monkeypatch, hits=[_hit(0.9)], bedrock=bedrock)

    with TestClient(app) as client:
        resp = client.post("/chat", json={"message": "手数料って無料?", "sessionId": "s1"})

    assert "".join(d for e, d in _parse_sse(resp.text) if e == "token") == "答え"


def test_chat_asks_for_the_product_even_when_the_search_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _BrokenSearcher(_FakeSearcher):
        async def search(
            self, query_vec: list[float], top_k: int, campaign_query: bool = False
        ) -> list[SearchHit]:
            raise DynamoAccessError("down")

    bedrock = _FakeBedrock(["unused"])
    bedrock.product_open = True
    _install(monkeypatch, hits=[], bedrock=bedrock)
    monkeypatch.setattr(app_module, "_searcher", _BrokenSearcher([]))

    with TestClient(app) as client:
        resp = client.post("/chat", json={"message": "手数料って無料?", "sessionId": "s1"})

    events = _parse_sse(resp.text)
    assert "".join(d for e, d in events if e == "token") == app_module.ASK_PRODUCT
    assert "error" not in dict(events)


def test_chat_still_asks_for_the_product_when_saving_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _BrokenHistory(_FakeHistory):
        async def append_turn(self, customer_id: str, turn: Any) -> None:
            raise DynamoAccessError("down")

    bedrock = _FakeBedrock(["unused"])
    bedrock.product_open = True
    _install(monkeypatch, hits=[_hit(0.9)], bedrock=bedrock, history=_BrokenHistory())

    with TestClient(app) as client:
        resp = client.post("/chat", json={"message": "手数料って無料?", "sessionId": "s1"})

    events = _parse_sse(resp.text)
    assert "".join(d for e, d in events if e == "token") == app_module.ASK_PRODUCT
    assert dict(events)["done"] == {"hit": True}


def test_chat_reply_to_the_product_question_is_answered(monkeypatch: pytest.MonkeyPatch) -> None:
    class _RecordingHistory(_FakeHistory):
        async def get_recent(self, customer_id: str, limit: int = 5) -> list[Any]:
            return [t for _, t in reversed(self.turns)][:limit]

    bedrock = _FakeBedrock(["答え"])
    bedrock.product_open = True
    history = _RecordingHistory()
    _install(monkeypatch, hits=[_hit(0.9)], bedrock=bedrock, history=history)

    with TestClient(app) as client:
        client.post("/chat", json={"message": "手数料って無料?", "sessionId": "s1"})
        assert bedrock.answered is False
        client.post("/chat", json={"message": "住宅ローンです", "sessionId": "s1"})

    # The reply follows a question asked back: no second product check, and
    # the answer may ask back once more (one of two used).
    assert bedrock.product_checked == ["手数料って無料?"]
    assert bedrock.answered is True
    assert bedrock.allow_clarifying is True
