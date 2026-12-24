"""Who may call the web chat API.

Two kinds of caller are let in:

- the shared demo key (``x-demo-key``), for local development, curl and the
  offline evaluation;
- a signed-in user of the chat's Cognito user pool (``Authorization: Bearer
  <access token>``), for the hosted chat page. The user pool has no self
  sign-up, so only users an administrator created can sign in.

Access tokens are checked with Cognito ``GetUser``, which rejects forged,
expired and revoked tokens; the token's claims are then read to make sure it
was issued to this user pool's chat client (``GetUser`` accepts a token from
any user pool in the region). A verified token is cached until it expires, at
most :data:`TOKEN_CACHE_TTL_S`.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import threading
import time
from typing import Any

from aws_lambda_powertools import Logger
from botocore.exceptions import BotoCoreError, ClientError

logger = Logger(child=True)

#: Longest time a verified token is trusted without asking Cognito again.
TOKEN_CACHE_TTL_S: float = 300.0

#: Most verified tokens kept in memory (one user, a few devices).
TOKEN_CACHE_MAX: int = 64


def _claims(token: str) -> dict[str, Any]:
    """Decode a JWT's payload without checking its signature.

    Only called after Cognito has accepted the token, so the claims are
    Cognito's own. Returns ``{}`` for anything that is not a JWT.
    """
    parts = token.split(".")
    if len(parts) != 3:
        return {}
    payload = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        claims = json.loads(base64.urlsafe_b64decode(payload))
    except (binascii.Error, ValueError):
        return {}
    return claims if isinstance(claims, dict) else {}


class CognitoTokenVerifier:
    """Check that an access token belongs to a signed-in user of one app client."""

    def __init__(self, user_pool_id: str, client_id: str, client: Any | None = None) -> None:
        region = user_pool_id.split("_", 1)[0]
        self._issuer = f"https://cognito-idp.{region}.amazonaws.com/{user_pool_id}"
        self._client_id = client_id
        if client is None:
            import boto3

            client = boto3.client("cognito-idp", region_name=region)
        self._client = client
        self._cache: dict[str, float] = {}
        self._lock = threading.Lock()

    def verify(self, token: str) -> bool:
        """Whether ``token`` is a live access token issued to this client.

        Fails closed: if Cognito cannot be reached, the token is rejected.
        """
        if not token:
            return False
        key = hashlib.sha256(token.encode()).hexdigest()
        now = time.time()
        with self._lock:
            until = self._cache.get(key)
            if until is not None:
                if until > now:
                    return True
                del self._cache[key]

        claims = _claims(token)
        if (
            claims.get("iss") != self._issuer
            or claims.get("client_id") != self._client_id
            or claims.get("token_use") != "access"
        ):
            return False
        try:
            self._client.get_user(AccessToken=token)
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code != "NotAuthorizedException":
                logger.warning("token check failed", extra={"code": code})
            return False
        except BotoCoreError:
            logger.warning("token check could not reach Cognito", exc_info=True)
            return False

        exp = claims.get("exp")
        expires = float(exp) if isinstance(exp, int | float) else now
        with self._lock:
            if len(self._cache) >= TOKEN_CACHE_MAX:
                self._cache.clear()
            self._cache[key] = min(expires, now + TOKEN_CACHE_TTL_S)
        return True
