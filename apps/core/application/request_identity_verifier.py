"""PyJWT-backed verification for authenticated HTTP request identities."""
from __future__ import annotations

from typing import Any, Sequence

import jwt
from jwt.exceptions import InvalidKeyError, PyJWTError

from packages.contracts.http_identity import (
    AuthenticatedPrincipal,
    AuthenticationError,
    AuthenticationUnavailable,
)


class PyJWTRequestIdentityVerifier:
    """Verify Bearer JWTs with explicitly injected configuration."""

    __slots__ = (
        "_verification_key",
        "_algorithms",
        "_issuer",
        "_audience",
        "_frozen",
    )

    def __setattr__(self, name: str, value: object) -> None:
        if getattr(self, "_frozen", False):
            raise AttributeError("JWT verifier configuration is immutable")
        object.__setattr__(self, name, value)

    def __init__(
        self,
        *,
        verification_key: str | bytes | None,
        algorithms: Sequence[str],
        issuer: str | None = None,
        audience: str | Sequence[str] | None = None,
    ) -> None:
        if isinstance(algorithms, (str, bytes)):
            raise AuthenticationUnavailable(
                "JWT verifier configuration is invalid"
            )
        try:
            configured_algorithms = tuple(algorithms)
        except TypeError as exc:
            raise AuthenticationUnavailable(
                "JWT verifier configuration is invalid"
            ) from exc
        if (
            not isinstance(verification_key, (str, bytes))
            or not verification_key
            or not configured_algorithms
            or any(
                not isinstance(item, str) or not item.strip()
                for item in configured_algorithms
            )
            or len(set(configured_algorithms)) != len(configured_algorithms)
            or any(item.lower() == "none" for item in configured_algorithms)
        ):
            raise AuthenticationUnavailable(
                "JWT verifier configuration is unavailable"
            )
        supported_algorithms = jwt.algorithms.get_default_algorithms()
        if any(
            item not in supported_algorithms or item == "none"
            for item in configured_algorithms
        ):
            raise AuthenticationUnavailable(
                "JWT verifier configuration uses an unsupported algorithm"
            )

        algorithm_families = {
            item: (
                "hmac"
                if item.startswith("HS")
                else "rsa"
                if item.startswith(("RS", "PS"))
                else "ec"
                if item.startswith("ES")
                else "eddsa"
                if item == "EdDSA"
                else "unsupported"
            )
            for item in configured_algorithms
        }
        families = set(algorithm_families.values())
        if "unsupported" in families or len(families) != 1:
            raise AuthenticationUnavailable(
                "JWT verifier configuration mixes incompatible algorithms"
            )
        try:
            for item in configured_algorithms:
                supported_algorithms[item].prepare_key(verification_key)
        except (InvalidKeyError, TypeError, ValueError) as exc:
            raise AuthenticationUnavailable(
                "JWT verification key is incompatible with configured "
                "algorithms"
            ) from exc
        if issuer is not None and (
            not isinstance(issuer, str) or not issuer.strip()
        ):
            raise AuthenticationUnavailable(
                "JWT verifier configuration is invalid"
            )
        if audience is not None:
            audiences: tuple[str, ...]
            if isinstance(audience, str):
                audiences = (audience,)
            elif isinstance(audience, Sequence) and not isinstance(
                audience, bytes
            ):
                audiences = tuple(audience)
            else:
                raise AuthenticationUnavailable(
                    "JWT verifier configuration is invalid"
                )
            if not audiences or any(
                not isinstance(item, str) or not item.strip()
                for item in audiences
            ):
                raise AuthenticationUnavailable(
                    "JWT verifier configuration is invalid"
                )
            audience = audiences[0] if isinstance(audience, str) else audiences

        self._verification_key = verification_key
        self._algorithms = configured_algorithms
        self._issuer = issuer.strip() if issuer is not None else None
        self._audience = audience
        self._frozen = True

    def verify_authorization_header(
        self,
        authorization: str | None,
    ) -> AuthenticatedPrincipal:
        if authorization is None or not authorization.strip():
            raise AuthenticationError("Authorization header is required")

        parts = authorization.strip().split()
        if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1]:
            raise AuthenticationError(
                "Authorization header must use Bearer scheme"
            )
        token = parts[1]

        options: dict[str, Any] = {"require": ["exp"]}
        decode_kwargs: dict[str, Any] = {
            "key": self._verification_key,
            "algorithms": self._algorithms,
            "options": options,
        }
        if self._issuer is not None:
            decode_kwargs["issuer"] = self._issuer
        if self._audience is not None:
            decode_kwargs["audience"] = self._audience

        try:
            claims = jwt.decode(token, **decode_kwargs)
        except InvalidKeyError as exc:
            raise AuthenticationUnavailable(
                "JWT verification configuration is invalid"
            ) from exc
        except PyJWTError as exc:
            raise AuthenticationError("Bearer token is invalid") from exc
        except (TypeError, ValueError) as exc:
            raise AuthenticationUnavailable(
                "JWT verification configuration is invalid"
            ) from exc

        try:
            workspace_id = claims["workspace_id"]
            user_id = claims["user_id"]
            if not isinstance(workspace_id, str):
                raise ValueError("workspace_id claim must be a string")
            if isinstance(user_id, bool) or not isinstance(user_id, int):
                raise ValueError("user_id claim must be an integer")
            return AuthenticatedPrincipal(
                workspace_id=workspace_id, user_id=user_id
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise AuthenticationError(
                "Bearer token identity claims are invalid"
            ) from exc
