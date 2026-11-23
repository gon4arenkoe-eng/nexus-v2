"""Bounded synthetic two-tenant fixture for the restored F-04 services."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
import json
import os
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession

from infra.persistence.models.platform_security import (
    ExternalIdentityBindingModel,
    WorkspaceModel,
)
from infra.persistence.repositories.platform_security import PlatformSecurityRepository
from infra.persistence.session import create_persistence_engine, create_session_factory
from packages.contracts.security import WorkspaceMembership, WorkspaceRole
from scripts.seed_phase11_f04_e2e import (
    _require_dev_bootstrap,
    _require_local_test_target,
    seed_records,
)

ISSUER = "http://127.0.0.1:18090/realms/nexus-local"
BASE = "http://127.0.0.1:18082"
OTHER_WORKSPACE = "f04-other-workspace"
OTHER_USER = 70002
OTHER_SUBJECT = "nexus-e2e-subject-0002"


def realm_document(password: str, other_password: str) -> dict:
    if min(len(password), len(other_password)) < 24:
        raise ValueError("Synthetic passwords must be generated for this run")
    path = Path(__file__).resolve().parents[1] / (
        "infra/local/phase11-f04/keycloak/nexus-local-realm.json"
    )
    realm = json.loads(path.read_text())
    if realm["realm"] != "nexus-local" or realm["users"]:
        raise ValueError("Unexpected synthetic realm template")
    realm["users"] = [
        {
            "id": subject, "username": username,
            "email": username + "@example.invalid", "firstName": "NEXUS",
            "lastName": "E2E", "enabled": True, "emailVerified": True,
            "credentials": [{"type": "password", "value": secret,
                             "temporary": False}],
        }
        for subject, username, secret in (
            ("nexus-e2e-subject-0001", "nexus-e2e-user", password),
            (OTHER_SUBJECT, "nexus-e2e-other", other_password),
        )
    ]
    return realm


async def seed_pair_records(session: AsyncSession, issuer: str) -> None:
    if issuer != ISSUER:
        raise ValueError("Unexpected synthetic issuer")
    await seed_records(session, issuer)
    workspace = await session.get(WorkspaceModel, OTHER_WORKSPACE)
    if workspace is None:
        session.add(WorkspaceModel(
            workspace_id=OTHER_WORKSPACE, name="F-04 Other Synthetic Workspace",
            owner_user_id=OTHER_USER, created_at=datetime.now(UTC),
        ))
    elif (workspace.owner_user_id != OTHER_USER
          or workspace.name != "F-04 Other Synthetic Workspace"):
        raise ValueError("Other synthetic workspace is incompatible")
    await session.flush()
    repository = PlatformSecurityRepository(session)
    member = await repository.get_membership(
        workspace_id=OTHER_WORKSPACE, user_id=OTHER_USER,
    )
    if member is None:
        await repository.put_membership(WorkspaceMembership(
            workspace_id=OTHER_WORKSPACE, user_id=OTHER_USER,
            role=WorkspaceRole.ADMIN, active=True,
        ))
    elif member.role != WorkspaceRole.ADMIN or not member.active:
        raise ValueError("Other synthetic membership is incompatible")
    await session.flush()
    key = (OTHER_WORKSPACE, issuer, OTHER_SUBJECT)
    binding = await session.get(ExternalIdentityBindingModel, key)
    if binding is None:
        await repository.create_external_identity_binding(
            workspace_id=OTHER_WORKSPACE, issuer=issuer,
            subject=OTHER_SUBJECT, user_id=OTHER_USER,
            actor_user_id=OTHER_USER, occurred_at=datetime.now(UTC),
        )
    elif (not binding.active or binding.user_id != OTHER_USER
          or binding.created_by_user_id != OTHER_USER):
        raise ValueError("Other synthetic identity binding is incompatible")
    await session.flush()


async def seed_pair() -> None:
    url = os.environ["NEXUS_V2_DATABASE_URL"]
    issuer = os.environ["NEXUS_OIDC_ISSUER"].rstrip("/")
    _require_dev_bootstrap(os.environ.get("NEXUS_F04_ENABLE_DEV_BOOTSTRAP"))
    _require_local_test_target(url, issuer)
    engine = create_persistence_engine(url)
    try:
        factory = create_session_factory(engine)
        async with factory() as session, session.begin():
            await seed_pair_records(session, issuer)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(seed_pair())
