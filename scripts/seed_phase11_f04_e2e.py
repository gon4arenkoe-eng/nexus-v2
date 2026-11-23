"""Seed only synthetic identity and tenant rows for the local F-04 runner."""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime
import os
from urllib.parse import urlsplit

from packages.contracts.security import WorkspaceMembership, WorkspaceRole
from sqlalchemy.ext.asyncio import AsyncSession

from infra.persistence.models.platform_security import (
    ExternalIdentityBindingModel,
    WorkspaceModel,
)
from infra.persistence.repositories.platform_security import (
    PlatformSecurityRepository,
)
from infra.persistence.session import (
    create_persistence_engine,
    create_session_factory,
)

WORKSPACE_ID = "f04-local-workspace"
USER_ID = 70001
ROLE = "ADMIN"
SUBJECT = "nexus-e2e-subject-0001"


async def seed_records(session: AsyncSession, issuer: str) -> None:
    """Create the synthetic tenant in explicit FK order, failing closed on drift."""  # noqa: E501
    now = datetime.now(UTC)
    repository = PlatformSecurityRepository(session)
    workspace = await session.get(WorkspaceModel, WORKSPACE_ID)
    if workspace is None:
        workspace = WorkspaceModel(
            workspace_id=WORKSPACE_ID,
            name="F-04 Synthetic Workspace",
            owner_user_id=USER_ID,
            created_at=now,
        )
        session.add(workspace)
    elif (
        workspace.name != "F-04 Synthetic Workspace"
        or workspace.owner_user_id != USER_ID
    ):
        raise ValueError("Existing F-04 workspace is incompatible")

    # The project session factory uses autoflush=False. Explicit flushes make
    # each dependent row visible to the next FK check in this transaction.
    await session.flush()

    membership = await repository.get_membership(
        workspace_id=WORKSPACE_ID, user_id=USER_ID
    )
    if membership is None:
        await repository.put_membership(
            WorkspaceMembership(
                workspace_id=WORKSPACE_ID,
                user_id=USER_ID,
                role=WorkspaceRole(ROLE),
                active=True,
            )
        )
    elif membership.role.value != ROLE or not membership.active:
        raise ValueError("Existing F-04 membership is incompatible")
    await session.flush()

    binding_key = (WORKSPACE_ID, issuer, SUBJECT)
    binding = await session.get(ExternalIdentityBindingModel, binding_key)
    if binding is None:
        await repository.create_external_identity_binding(
            workspace_id=WORKSPACE_ID,
            issuer=issuer,
            subject=SUBJECT,
            user_id=USER_ID,
            actor_user_id=USER_ID,
            occurred_at=now,
        )
    elif (
        binding.user_id != USER_ID
        or not binding.active
        or binding.created_by_user_id != USER_ID
    ):
        raise ValueError("Existing F-04 identity binding is incompatible")
    await session.flush()


def _require_local_test_target(database_url: str, issuer: str) -> None:
    database = urlsplit(database_url)
    identity = urlsplit(issuer)
    if (
        database.scheme != "postgresql+asyncpg"
        or database.hostname not in {"127.0.0.1", "localhost"}
        or database.port != 15439
        or database.path != "/nexus_f04"
        or database.username != "nexus_f04"
        or identity.scheme != "http"
        or identity.hostname not in {"127.0.0.1", "localhost"}
        or identity.port != 18090
        or identity.path != "/realms/nexus-local"
    ):
        raise RuntimeError("F-04 seed is restricted to its local test services")  # noqa: E501


def _require_dev_bootstrap(enabled: str | None) -> None:
    if enabled != "1":
        raise RuntimeError("F-04 synthetic admin requires explicit dev-bootstrap")  # noqa: E501


async def seed() -> None:
    database_url = os.environ["NEXUS_V2_DATABASE_URL"]
    issuer = os.environ["NEXUS_OIDC_ISSUER"].rstrip("/")
    _require_dev_bootstrap(os.environ.get("NEXUS_F04_ENABLE_DEV_BOOTSTRAP"))
    _require_local_test_target(database_url, issuer)
    engine = create_persistence_engine(database_url)
    factory = create_session_factory(engine)
    try:
        async with factory() as session:
            async with session.begin():
                await seed_records(session, issuer)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(seed())
