"""Access-token validation for Amazon Cognito (OAuth 2.1 authorization code flow with PKCE).

Checks: RS256 signature against the pool's JWKS, issuer, audience (client_id for access tokens),
token_use == "access", and expiry.  The validated subject becomes the user ID for row-level security;
the token itself is never forwarded to downstream systems.
"""
from __future__ import annotations

import json
import time
import urllib.request
from contextvars import ContextVar
from dataclasses import dataclass

from jose import jwt
from jose.exceptions import JWTError

current_user: ContextVar[str | None] = ContextVar("current_user", default=None)


class Unauthorized(Exception):
    pass


@dataclass
class TokenVerifier:
    issuer: str
    client_id: str
    jwks: dict | None = None            # injected for local development and tests; fetched otherwise
    _fetched_at: float = 0.0

    def __post_init__(self) -> None:
        self._static = self.jwks is not None

    @classmethod
    def for_cognito(cls, region: str, user_pool_id: str, client_id: str) -> TokenVerifier:
        return cls(f"https://cognito-idp.{region}.amazonaws.com/{user_pool_id}", client_id)

    def _keys(self) -> dict:
        if not self._static and (self.jwks is None or time.time() - self._fetched_at > 3600):
            with urllib.request.urlopen(f"{self.issuer}/.well-known/jwks.json", timeout=10) as resp:
                self.jwks = json.loads(resp.read())
            self._fetched_at = time.time()
        return self.jwks

    def verify(self, token: str) -> str:
        """Return the validated user ID (the token's subject) or raise Unauthorized."""
        try:
            header = jwt.get_unverified_header(token)
            key = next(k for k in self._keys()["keys"] if k["kid"] == header["kid"])
            claims = jwt.decode(token, key, algorithms=["RS256"], issuer=self.issuer,
                                options={"verify_aud": False})
        except (JWTError, StopIteration, KeyError) as exc:
            raise Unauthorized(f"invalid token: {exc}") from exc
        if claims.get("token_use") != "access":
            raise Unauthorized("not an access token")
        if claims.get("client_id") != self.client_id:     # Cognito access tokens carry client_id, not aud
            raise Unauthorized("token issued for a different client")
        return claims["sub"]
