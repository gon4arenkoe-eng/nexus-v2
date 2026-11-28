"""Workspace administrator operations for external identity bindings."""
from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from apps.core.application.http_identity import authorize_principal
from infra.persistence.repositories.platform_security import (
    PlatformSecurityRepository,
)
from packages.contracts.http_identity import AuthenticatedPrincipal
from packages.contracts.security import Permission, WorkspaceMembership


class IdentityBindingAdminService:
    """Manage bindings only for an authenticated workspace administrator."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._repository = PlatformSecurityRepository(session)

    async def bind(
        self,
        *,
        actor: AuthenticatedPrincipal,
        issuer: str,
        subject: str,
        user_id: int,
        occurred_at: datetime | None = None,
    ) -> None:
        await self._authorize(actor)
        target = await self._repository.get_membership(
            workspace_id=actor.workspace_id, user_id=user_id
        )
        if target is None or not target.active:
            raise PermissionError("active workspace membership is required")
        await self._repository.create_external_identity_binding(
            workspace_id=actor.workspace_id,
            issuer=_required_text(issuer, "issuer"),
            subject=_required_text(subject, "subject"),
            user_id=user_id,
            actor_user_id=actor.user_id,
            occurred_at=occurred_at or datetime.now(UTC),
        )

    async def revoke(
        self,
        *,
        actor: AuthenticatedPrincipal,
        issuer: str,
        subject: str,
        occurred_at: datetime | None = None,
    ) -> bool:
        await self._authorize(actor)
        return await self._repository.revoke_external_identity_binding(
            workspace_id=actor.workspace_id,
            issuer=_required_text(issuer, "issuer"),
            subject=_required_text(subject, "subject"),
            actor_user_id=actor.user_id,
            occurred_at=occurred_at or datetime.now(UTC),
        )

    async def rebind(
        self,
        *,
        actor: AuthenticatedPrincipal,
        old_issuer: str,
        old_subject: str,
        new_issuer: str,
        new_subject: str,
        user_id: int,
        occurred_at: datetime | None = None,
    ) -> None:
        """Replace a binding atomically in the caller-owned transaction."""
        moment = occurred_at or datetime.now(UTC)
        old_binding = await self._repository.get_external_identity_binding(
            workspace_id=actor.workspace_id,
            issuer=_required_text(old_issuer, "old_issuer"),
            subject=_required_text(old_subject, "old_subject"),
        )
        if old_binding is None or old_binding[1] != user_id:
            raise PermissionError("active identity binding is required")
        revoked = await self.revoke(
            actor=actor, issuer=old_issuer, subject=old_subject,
            occurred_at=moment,
        )
        if not revoked:
            raise RuntimeError("identity binding changed concurrently")
        await self.bind(
            actor=actor, issuer=new_issuer, subject=new_subject,
            user_id=user_id, occurred_at=moment,
        )

    async def _authorize(self, actor: AuthenticatedPrincipal) -> None:
        membership = await self._repository.get_membership(
            workspace_id=actor.workspace_id, user_id=actor.user_id
        )
        decision = authorize_principal(
            principal=actor,
            membership=membership,
            permission=Permission.MEMBERSHIP_MANAGE,
        )
        if not decision.granted:
            raise PermissionError(
                "workspace administrator permission required"
            )

    async def resolve(
        self, *, workspace_id: str, issuer: str, subject: str
    ) -> AuthenticatedPrincipal | None:
        """Resolve verified iss/sub within a selected tenant and membership."""
        membership = await self.resolve_membership(
            workspace_id=workspace_id, issuer=issuer, subject=subject
        )
        if membership is None:
            return None
        return AuthenticatedPrincipal(
            workspace_id=membership.workspace_id, user_id=membership.user_id
        )

    async def resolve_membership(
        self, *, workspace_id: str, issuer: str, subject: str
    ) -> WorkspaceMembership | None:
        """Return the active membership for a verified identity in this tenant."""
        binding = await self._repository.get_external_identity_binding(
            workspace_id=_required_text(workspace_id, "workspace_id"),
            issuer=_required_text(issuer, "issuer"),
            subject=_required_text(subject, "subject"),
        )
        if binding is None:
            return None
        membership = await self._repository.get_membership(
            workspace_id=binding[0], user_id=binding[1]
        )
        if membership is None or not membership.active:
            return None
        return membership


def _required_text(value: str, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be non-empty")
    return value.strip()
