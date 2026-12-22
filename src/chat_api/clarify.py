"""Count the web chat's clarifying questions in a row.

After each streamed reply the chat asks
:meth:`~src.common.bedrock_client.BedrockClient.is_clarifying_question` whether
it asked the customer back, and saves the turn with ``kind="clarify"`` if so.
:func:`clarifications_in_a_row` counts those turns so the chat stops asking back
after :data:`~src.common.bedrock_client.MAX_CLARIFICATIONS`.

Shared by the chat endpoint and the offline evaluation (scripts/rag_eval).
"""

from __future__ import annotations

from collections.abc import Sequence

from src.session_manager.history import ConversationTurn

#: ``ConversationTurn.kind`` for an assistant turn that asked a clarifying question.
TURN_KIND_CLARIFY = "clarify"


def clarifications_in_a_row(turns_newest_first: Sequence[ConversationTurn]) -> int:
    """Count the assistant turns that asked a clarifying question, newest first,
    stopping at the first assistant turn that did not."""
    count = 0
    for turn in turns_newest_first:
        if turn.role != "assistant":
            continue
        if turn.kind != TURN_KIND_CLARIFY:
            break
        count += 1
    return count
