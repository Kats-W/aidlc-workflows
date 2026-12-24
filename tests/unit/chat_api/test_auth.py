"""Unit tests for :mod:`src.chat_api.auth`."""

from __future__ import annotations

import base64
import json
import time
from typing import Any
from unittest.mock import MagicMock

from botocore.exceptions import ClientError, EndpointConnectionError

from src.chat_api.auth import CognitoTokenVerifier

POOL = "ap-northeast-1_Pool1"
CLIENT = "client-1"
ISS = f"https://cognito-idp.ap-northeast-1.amazonaws.com/{POOL}"


def _token(**claims: Any) -> str:
    body = {"iss": ISS, "client_id": CLIENT, "token_use": "access", "exp": time.time() + 3600}
    body.update(claims)
    payload = base64.urlsafe_b64encode(json.dumps(body).encode()).decode().rstrip("=")
    return f"header.{payload}.signature"


def _verifier(client: MagicMock | None = None) -> tuple[CognitoTokenVerifier, MagicMock]:
    client = client or MagicMock()
    return CognitoTokenVerifier(POOL, CLIENT, client=client), client


def test_accepts_a_token_cognito_accepts() -> None:
    verifier, client = _verifier()
    token = _token()
    assert verifier.verify(token) is True
    client.get_user.assert_called_once_with(AccessToken=token)


def test_caches_a_verified_token() -> None:
    verifier, client = _verifier()
    token = _token()
    assert verifier.verify(token) and verifier.verify(token)
    assert client.get_user.call_count == 1


def test_rejects_what_cognito_rejects() -> None:
    client = MagicMock()
    client.get_user.side_effect = ClientError(
        {"Error": {"Code": "NotAuthorizedException"}}, "GetUser"
    )
    verifier, _ = _verifier(client)
    assert verifier.verify(_token()) is False


def test_fails_closed_when_cognito_is_unreachable() -> None:
    client = MagicMock()
    client.get_user.side_effect = EndpointConnectionError(endpoint_url="https://cognito")
    verifier, _ = _verifier(client)
    assert verifier.verify(_token()) is False


def test_rejects_tokens_for_another_pool_client_or_use_without_asking() -> None:
    verifier, client = _verifier()
    other_pool = ISS.replace("Pool1", "Pool2")
    assert verifier.verify(_token(iss=other_pool)) is False
    assert verifier.verify(_token(client_id="other")) is False
    assert verifier.verify(_token(token_use="id")) is False
    assert verifier.verify("not-a-jwt") is False
    assert verifier.verify("a.!!!.c") is False
    assert verifier.verify("") is False
    client.get_user.assert_not_called()


def test_expired_cache_entry_asks_again() -> None:
    verifier, client = _verifier()
    token = _token(exp=time.time() - 1)
    assert verifier.verify(token) is True
    assert verifier.verify(token) is True
    assert client.get_user.call_count == 2
