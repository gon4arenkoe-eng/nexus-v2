"""HTTP principal to canonical NEXUS authorization bridge."""
from __future__ import annotations

from apps.core.application.platform_security import AccessControlService
from packages.contracts.http_identity import AuthenticatedPrincipal
from packages.contracts.security import (
    AccessDecision,
    Permission,
    WorkspaceMembership,
)


def authorize_principal(
    *,
    principal: AuthenticatedPrincipal,
    membership: WorkspaceMembership | None,
    permission: Permission,
) -> AccessDecision:
    """Authorize an HTTP principal against canonical membership."""
    if membership is None:
        return AccessControlService().decide(
            membership=None,
            permission=permission,
        )

    if (
        membership.workspace_id != principal.workspace_id
        or membership.user_id != principal.user_id
    ):
        return AccessDecision(
            workspace_id=principal.workspace_id,
            user_id=principal.user_id,
            permission=permission,
            granted=False,
            reason="principal membership mismatch",
        )

    return AccessControlService().decide(
        membership=membership,
        permission=permission,
    )
