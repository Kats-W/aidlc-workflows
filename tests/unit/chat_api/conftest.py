"""Shared fixtures for the chat API tests."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _open_api_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests call the API without credentials unless they configure some."""
    monkeypatch.setenv("CHAT_ALLOW_ANONYMOUS", "1")
    for name in ("DEMO_API_KEY", "CHAT_USER_POOL_ID", "CHAT_USER_POOL_CLIENT_ID"):
        monkeypatch.delenv(name, raising=False)
