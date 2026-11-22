"""Fail-closed RS256 access-token verification against trusted OIDC JWKS."""
from __future__ import annotations

from urllib.parse import urlparse

import jwt
from jwt.exceptions import PyJWKClientConnectionError, PyJWTError

from packages.contracts.http_identity import (
    AuthenticationError,
    AuthenticationUnavailable,
    VerifiedExternalIdentity,
)


class OidcJwksIdentityVerifier:
    """Verify Keycloak access tokens before trusting identity claims."""

    __slots__ = ("_issuer", "_audience", "_jwks", "_frozen")

    def __setattr__(self, name: str, value: object) -> None:
        if getattr(self, "_frozen", False):
            raise AttributeError("OIDC verifier configuration is immutable")
        object.__setattr__(self, name, value)

    def __init__(
        self,
        *,
        issuer: str,
        audience: str,
        jwks_uri: str,
        timeout_seconds: float = 5.0,
        cache_lifespan_seconds: float = 300.0,
    ) -> None:
        parsed_issuer = urlparse(issuer)
        parsed_jwks = urlparse(jwks_uri)
        issuer_is_local_http = (
            parsed_issuer.scheme == "http"
            and parsed_issuer.hostname in {"localhost", "127.0.0.1", "::1"}
        )
        jwks_is_local_http = (
            parsed_jwks.scheme == "http"
            and parsed_jwks.hostname in {"localhost", "127.0.0.1", "::1"}
        )
        if (
            (parsed_issuer.scheme != "https" and not issuer_is_local_http)
            or not parsed_issuer.netloc
            or not issuer.strip()
            or not audience.strip()
            or (parsed_jwks.scheme != "https" and not jwks_is_local_http)
            or not parsed_jwks.netloc
            or timeout_seconds <= 0
            or cache_lifespan_seconds <= 0
        ):
            raise AuthenticationUnavailable(
                "OIDC verifier configuration is invalid"
            )
        self._issuer = issuer.rstrip("/")
        self._audience = audience
        try:
            self._jwks = jwt.PyJWKClient(
                jwks_uri,
                cache_keys=True,
                cache_jwk_set=True,
                lifespan=cache_lifespan_seconds,
                timeout=timeout_seconds,
            )
        except (TypeError, ValueError) as exc:
            raise AuthenticationUnavailable(
                "OIDC verifier configuration is invalid"
            ) from exc
        self._frozen = True

    def verify_authorization_header(
        self, authorization: str | None
    ) -> VerifiedExternalIdentity:
        if authorization is None or not authorization.strip():
            raise AuthenticationError("Authorization header is required")
        parts = authorization.strip().split()
        if len(parts) != 2 or parts[0].lower() != "bearer":
            raise AuthenticationError(
                "Authorization header must use Bearer scheme"
            )
        token = parts[1]
        try:
            header = jwt.get_unverified_header(token)
            if (
                header.get("alg") != "RS256"
                or not isinstance(header.get("kid"), str)
            ):
                raise AuthenticationError("Bearer token header is invalid")
            signing_key = self._jwks.get_signing_key_from_jwt(token).key
            claims = jwt.decode(
                token,
                key=signing_key,
                algorithms=["RS256"],
                issuer=self._issuer,
                audience=self._audience,
                options={"require": ["exp", "iss", "sub", "aud"]},
            )
        except PyJWKClientConnectionError as exc:
            raise AuthenticationUnavailable(
                "OIDC signing keys are unavailable"
            ) from exc
        except AuthenticationError:
            raise
        except jwt.exceptions.PyJWKClientError as exc:
            raise AuthenticationError(
                "Bearer token signing key is unknown"
            ) from exc
        except PyJWTError as exc:
            raise AuthenticationError("Bearer token is invalid") from exc
        except Exception as exc:
            # JWKS transport, malformed key-set, and unknown-kid refresh errors
            # must fail closed and surface as service unavailability.
            raise AuthenticationUnavailable(
                "OIDC signing keys are unavailable"
            ) from exc
        issuer = claims.get("iss")
        subject = claims.get("sub")
        if (
            not isinstance(issuer, str)
            or issuer.rstrip("/") != self._issuer
            or not isinstance(subject, str)
            or not subject.strip()
        ):
            raise AuthenticationError(
                "Bearer token identity claims are invalid"
            )
        return VerifiedExternalIdentity(issuer=issuer, subject=subject)
