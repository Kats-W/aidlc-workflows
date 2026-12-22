from __future__ import annotations

from src.chat_api.clarify import clarifications_in_a_row
from src.session_manager.history import ConversationTurn


def _t(role: str, kind: str = "") -> ConversationTurn:
    return ConversationTurn(role=role, text="", timestamp="", contact_id="", channel="", kind=kind)


def test_clarifications_in_a_row_counts_until_an_answer() -> None:
    turns = [
        _t("user"),
        _t("assistant", "clarify"),
        _t("user"),
        _t("assistant", "clarify"),
        _t("user"),
        _t("assistant"),
        _t("assistant", "clarify"),
    ]
    assert clarifications_in_a_row(turns) == 2
    assert clarifications_in_a_row([_t("user"), _t("assistant", "fallback")]) == 0
    assert clarifications_in_a_row([]) == 0
