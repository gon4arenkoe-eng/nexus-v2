"""Authenticated HTTP identity contracts for NEXUS V2 Control Plane."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True, slots=True)
class AuthenticatedPrincipal:
    workspace_id: str
    user_id: int

    def __post_init__(self) -> None:
        workspace_id = self.workspace_id.strip()
        if not workspace_id:
            raise ValueError("workspace_id must be non-empty")
        if (
            isinstance(self.user_id, bool)
            or not isinstance(self.user_id, int)
            or self.user_id <= 0
        ):
            raise ValueError("user_id must be a positive integer")
        object.__setattr__(self, "workspace_id", workspace_id)


class AuthenticationError(RuntimeError):
    """Request authentication failed."""


class AuthenticationUnavailable(RuntimeError):
    """Configured request authenticator is unavailable."""


class RequestIdentityVerifier(Protocol):
    def verify_authorization_header(
        self,
        authorization: str | None,
    ) -> AuthenticatedPrincipal:
        """Return a cryptographically authenticated request principal."""


@dataclass(frozen=True, slots=True)
class VerifiedExternalIdentity:
    """An issuer and subject authenticated by a trusted OIDC issuer."""

    issuer: str
    subject: str

    def __post_init__(self) -> None:
        if not self.issuer.strip() or not self.subject.strip():
            raise ValueError("verified identity requires issuer and subject")
