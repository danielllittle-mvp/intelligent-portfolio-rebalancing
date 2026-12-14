"""Local development tokens: a throwaway RSA key, a JWKS file, and access tokens for two users.

Run: python -m copilot.devtokens --out .dev   then start the app with DEV_JWKS_FILE=.dev/jwks.json
These tokens mirror the shape of Cognito access tokens.  Never use them outside local development.
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from jose import jwk, jwt

ISSUER = "https://dev.local/copilot"
CLIENT_ID = "dev-client"


def make_keypair(kid: str = "dev-key-1") -> tuple[str, dict]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    public = jwk.construct(key.public_key().public_bytes(serialization.Encoding.PEM,
                                                         serialization.PublicFormat.SubjectPublicKeyInfo).decode(),
                           "RS256").to_dict()
    public.update({"kid": kid, "use": "sig", "alg": "RS256"})
    public = {k: (v.decode() if isinstance(v, bytes) else v) for k, v in public.items()}
    return pem, {"keys": [public]}


def issue(pem: str, subject: str, kid: str = "dev-key-1", issuer: str = ISSUER, client_id: str = CLIENT_ID,
          ttl: int = 3600, token_use: str = "access") -> str:
    now = int(time.time())
    claims = {"sub": subject, "iss": issuer, "client_id": client_id, "token_use": token_use,
              "iat": now, "exp": now + ttl}
    return jwt.encode(claims, pem, algorithm="RS256", headers={"kid": kid})


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=".dev")
    out = Path(ap.parse_args().out)
    out.mkdir(exist_ok=True)
    pem, jwks = make_keypair()
    (out / "jwks.json").write_text(json.dumps(jwks))
    for user in ("user-a", "user-b", "user-c"):
        (out / f"{user}.token").write_text(issue(pem, user))
    print(f"Wrote {out}/jwks.json and tokens for user-a, user-b, and user-c (compliance reviewer)")
