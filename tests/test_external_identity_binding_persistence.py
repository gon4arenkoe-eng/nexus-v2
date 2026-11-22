from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from infra.persistence.base import PersistenceBase
from infra.persistence.models.platform_security import (
    ExternalIdentityBindingAuditModel,
    ExternalIdentityBindingModel,
    WorkspaceMembershipModel,
)
from apps.core.application.identity_binding_admin import (
    IdentityBindingAdminService,
)
from packages.contracts.http_identity import AuthenticatedPrincipal
from infra.persistence.repositories.platform_security import (
    PlatformSecurityRepository,
    _restore_utc,
)


pytest.importorskip("aiosqlite")


def test_external_identity_binding_is_tenant_scoped_and_fail_closed() -> None:
    async def scenario() -> None:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as connection:
            await connection.run_sync(PersistenceBase.metadata.create_all)
        factory = async_sessionmaker(
            engine, class_=AsyncSession, expire_on_commit=False
        )
        now = datetime(2026, 10, 18, tzinfo=UTC)
        try:
            async with factory() as session:
                session.add_all([
                    WorkspaceMembershipModel(
                        workspace_id="tenant-a", user_id=1,
                        role="ADMIN", active=True,
                    ),
                    WorkspaceMembershipModel(
                        workspace_id="tenant-b", user_id=1,
                        role="VIEWER", active=True,
                    ),
                ])
                await session.flush()
                session.add_all([
                    ExternalIdentityBindingModel(
                        workspace_id="tenant-a", issuer="https://idp/realm",
                        subject="same-sub", user_id=1, active=True,
                        created_by_user_id=1, created_at=now,
                    ),
                    ExternalIdentityBindingModel(
                        workspace_id="tenant-b", issuer="https://idp/realm",
                        subject="same-sub", user_id=1, active=True,
                        created_by_user_id=1, created_at=now,
                    ),
                ])
                await session.commit()

            async with factory() as session:
                repository = PlatformSecurityRepository(session)
                assert await repository.get_external_identity_binding(
                    workspace_id="tenant-a", issuer="https://idp/realm",
                    subject="same-sub",
                ) == ("tenant-a", 1)
                assert await repository.get_external_identity_binding(
                    workspace_id="tenant-b", issuer="https://idp/realm",
                    subject="same-sub",
                ) == ("tenant-b", 1)
                assert await repository.get_external_identity_binding(
                    workspace_id="tenant-c", issuer="https://idp/realm",
                    subject="same-sub",
                ) is None

            async with factory() as session:
                session.add(ExternalIdentityBindingModel(
                    workspace_id="tenant-a", issuer="https://idp/realm",
                    subject="second-sub", user_id=1, active=True,
                    created_by_user_id=1, created_at=now,
                ))
                with pytest.raises(IntegrityError):
                    await session.commit()
                await session.rollback()

            async with factory() as session:
                binding = await session.get(
                    ExternalIdentityBindingModel,
                    ("tenant-a", "https://idp/realm", "same-sub"),
                )
                assert binding is not None
                binding.active = False
                binding.revoked_by_user_id = 1
                binding.revoked_at = now
                await session.commit()
            async with factory() as session:
                assert await PlatformSecurityRepository(
                    session
                ).get_external_identity_binding(
                    workspace_id="tenant-a", issuer="https://idp/realm",
                    subject="same-sub",
                ) is None
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_binding_admin_authorization_rebind_and_revoke_audit() -> None:
    async def scenario() -> None:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as connection:
            await connection.run_sync(PersistenceBase.metadata.create_all)
        factory = async_sessionmaker(
            engine, class_=AsyncSession, expire_on_commit=False
        )
        now = datetime(2026, 10, 18, tzinfo=UTC)
        try:
            async with factory() as session:
                session.add_all([
                    WorkspaceMembershipModel(
                        workspace_id="tenant-a", user_id=1,
                        role="ADMIN", active=True,
                    ),
                    WorkspaceMembershipModel(
                        workspace_id="tenant-a", user_id=2,
                        role="VIEWER", active=True,
                    ),
                ])
                await session.commit()
            admin = AuthenticatedPrincipal("tenant-a", 1)
            viewer = AuthenticatedPrincipal("tenant-a", 2)
            async with factory() as session:
                service = IdentityBindingAdminService(session)
                with pytest.raises(PermissionError):
                    await service.bind(
                        actor=viewer, issuer="https://idp.test",
                        subject="subject", user_id=2, occurred_at=now,
                    )
                await service.bind(
                    actor=admin, issuer="https://idp.test",
                    subject="old-sub", user_id=2, occurred_at=now,
                )
                await session.commit()
            async with factory() as session:
                service = IdentityBindingAdminService(session)
                assert await service.resolve(
                    workspace_id="tenant-a", issuer="https://idp.test",
                    subject="old-sub",
                ) == AuthenticatedPrincipal("tenant-a", 2)
                await service.rebind(
                    actor=admin, old_issuer="https://idp.test",
                    old_subject="old-sub", new_issuer="https://idp.test",
                    new_subject="new-sub", user_id=2, occurred_at=now,
                )
                await session.commit()
            async with factory() as session:
                service = IdentityBindingAdminService(session)
                assert await service.resolve(
                    workspace_id="tenant-a", issuer="https://idp.test",
                    subject="old-sub",
                ) is None
                assert await service.resolve(
                    workspace_id="tenant-a", issuer="https://idp.test",
                    subject="new-sub",
                ) == AuthenticatedPrincipal("tenant-a", 2)
                assert await service.revoke(
                    actor=admin, issuer="https://idp.test",
                    subject="new-sub", occurred_at=now,
                ) is True
                await session.commit()
                audits = list((await session.scalars(
                    select(ExternalIdentityBindingAuditModel)
                )).all())
                assert len(audits) == 4
                assert all(item.actor_user_id == 1 for item in audits)
                assert all(
                    _restore_utc(item.occurred_at) == now for item in audits
                )
                assert {item.action for item in audits} == {"CREATE", "REVOKE"}
                assert all(
                    item.old_state_json is not None
                    for item in audits
                    if item.action == "REVOKE"
                )
                assert all(item.new_state_json is not None for item in audits)
        finally:
            await engine.dispose()

    from sqlalchemy import select

    asyncio.run(scenario())
