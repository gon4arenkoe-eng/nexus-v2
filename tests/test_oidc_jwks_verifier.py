from __future__ import annotations

from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from apps.core.application import oidc_jwks_verifier
from apps.core.application.oidc_jwks_verifier import OidcJwksIdentityVerifier
from packages.contracts.http_identity import (
    AuthenticationError,
    AuthenticationUnavailable,
)


ISSUER = "https://id.example.test/realms/nexus"
AUDIENCE = "nexus-control-plane"


class FakeJwks:
    def __init__(self, key: object) -> None:
        self.key = key

    def get_signing_key_from_jwt(self, token: str) -> object:
        header = jwt.get_unverified_header(token)
        if header.get("kid") != "key-1":
            raise jwt.exceptions.PyJWKClientError("unknown kid")
        return type("SigningKey", (), {"key": self.key})()


@pytest.fixture
def rsa_keys() -> tuple[object, object]:
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return private, private.public_key()


def _token(private: object, **overrides: object) -> str:
    now = datetime.now(UTC)
    claims: dict[str, object] = {
        "iss": ISSUER, "sub": "subject-1", "aud": AUDIENCE,
        "iat": now, "exp": now + timedelta(minutes=5),
    }
    claims.update(overrides)
    return jwt.encode(
        claims, private, algorithm="RS256", headers={"kid": "key-1"}
    )


def _verifier(
    monkeypatch: pytest.MonkeyPatch, key: object
) -> OidcJwksIdentityVerifier:
    monkeypatch.setattr(
        oidc_jwks_verifier.jwt,
        "PyJWKClient",
        lambda *args, **kwargs: FakeJwks(key),
    )
    return OidcJwksIdentityVerifier(
        issuer=ISSUER, audience=AUDIENCE,
        jwks_uri=f"{ISSUER}/protocol/openid-connect/certs",
    )


def test_oidc_verifies_rs256_issuer_audience_and_subject(
    monkeypatch: pytest.MonkeyPatch, rsa_keys: tuple[object, object]
) -> None:
    private, public = rsa_keys
    identity = _verifier(monkeypatch, public).verify_authorization_header(
        f"Bearer {_token(private)}"
    )
    assert (identity.issuer, identity.subject) == (ISSUER, "subject-1")


@pytest.mark.parametrize(
    "claims",
    [
        {"iss": "https://attacker.test"},
        {"aud": "other-service"},
        {"exp": datetime.now(UTC) - timedelta(seconds=10)},
        {"sub": ""},
    ],
)
def test_oidc_rejects_invalid_claims(
    monkeypatch: pytest.MonkeyPatch,
    rsa_keys: tuple[object, object],
    claims: dict[str, object],
) -> None:
    private, public = rsa_keys
    verifier = _verifier(monkeypatch, public)
    with pytest.raises(AuthenticationError):
        verifier.verify_authorization_header(
            f"Bearer {_token(private, **claims)}"
        )


def test_oidc_rejects_bad_signature_and_unknown_kid(
    monkeypatch: pytest.MonkeyPatch, rsa_keys: tuple[object, object]
) -> None:
    private, public = rsa_keys
    other_private = rsa.generate_private_key(
        public_exponent=65537, key_size=2048
    )
    verifier = _verifier(monkeypatch, public)
    with pytest.raises(AuthenticationError):
        verifier.verify_authorization_header(f"Bearer {_token(other_private)}")
    unknown = jwt.encode(
        {"iss": ISSUER, "sub": "subject-1", "aud": AUDIENCE,
         "exp": datetime.now(UTC) + timedelta(minutes=5)},
        private, algorithm="RS256", headers={"kid": "unknown"},
    )
    with pytest.raises(AuthenticationError):
        verifier.verify_authorization_header(f"Bearer {unknown}")


def test_oidc_jwks_refreshes_for_rotated_kid(
    rsa_keys: tuple[object, object],
) -> None:
    first_private, first_public = rsa_keys
    second_private = rsa.generate_private_key(
        public_exponent=65537, key_size=2048
    )

    class JwksHandler(BaseHTTPRequestHandler):
        jwks: dict[str, object] = {}

        def do_GET(self) -> None:
            body = json.dumps(self.jwks).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, _format: str, *_args: object) -> None:
            return

    def jwks(public_key: object, kid: str) -> dict[str, object]:
        key = jwt.algorithms.RSAAlgorithm.to_jwk(
            public_key, as_dict=True
        )
        key.update({"kid": kid, "use": "sig", "alg": "RS256"})
        return {"keys": [key]}

    JwksHandler.jwks = jwks(first_public, "key-1")
    server = ThreadingHTTPServer(("127.0.0.1", 0), JwksHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        uri = f"http://127.0.0.1:{server.server_port}/jwks"
        verifier = OidcJwksIdentityVerifier(
            issuer=ISSUER, audience=AUDIENCE, jwks_uri=uri,
            cache_lifespan_seconds=60,
        )
        verifier.verify_authorization_header(
            f"Bearer {_token(first_private)}"
        )
        JwksHandler.jwks = jwks(second_private.public_key(), "key-2")
        # Model a key rotation after the library's bounded refresh cooldown.
        verifier._jwks._last_successful_fetch = time.monotonic() - 31
        rotated = jwt.encode(
            {
                "iss": ISSUER, "sub": "subject-1", "aud": AUDIENCE,
                "iat": datetime.now(UTC),
                "exp": datetime.now(UTC) + timedelta(minutes=5),
            },
            second_private,
            algorithm="RS256",
            headers={"kid": "key-2"},
        )
        identity = verifier.verify_authorization_header(
            f"Bearer {rotated}"
        )
        assert identity.subject == "subject-1"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def test_oidc_bad_configuration_fails_closed() -> None:
    with pytest.raises(AuthenticationUnavailable):
        OidcJwksIdentityVerifier(
            issuer="http://id.example.test", audience=AUDIENCE,
            jwks_uri="http://id.example.test/jwks",
        )
