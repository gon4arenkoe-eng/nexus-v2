from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest
from sqlalchemy import event, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from apps.core.application.http_identity import authorize_principal
from infra.persistence.base import PersistenceBase
from infra.persistence.models.platform_security import (
    ExternalIdentityBindingModel,
    WorkspaceMembershipModel,
    WorkspaceModel,
)
from packages.contracts.security import (
    Permission,
    WorkspaceMembership,
    WorkspaceRole,
    permissions_for_role,
)
from packages.contracts.http_identity import AuthenticatedPrincipal
from scripts.seed_phase11_f04_e2e import (
    ROLE,
    SUBJECT,
    USER_ID,
    WORKSPACE_ID,
    _require_dev_bootstrap,
    _require_local_test_target,
    seed_records,
)

pytest.importorskip("aiosqlite")
ISSUER = "http://127.0.0.1:18090/realms/nexus-local"


async def _factory(database_path=None):
    url = (
        f"sqlite+aiosqlite:///{database_path}"
        if database_path
        else "sqlite+aiosqlite:///:memory:"
    )
    engine = create_async_engine(url)

    @event.listens_for(engine.sync_engine, "connect")
    def _foreign_keys(connection, _record):
        connection.execute("PRAGMA foreign_keys=ON")

    async def setup():
        async with engine.begin() as connection:
            await connection.run_sync(PersistenceBase.metadata.create_all)

    await setup()
    return engine, async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False, autoflush=False)  # noqa: E501


def test_seed_missing_membership_is_rejected_by_fk():
    async def scenario():
        engine, factory = await _factory()
        try:
            async with factory() as session:
                session.add(WorkspaceModel(
                    workspace_id=WORKSPACE_ID, name="F-04 Synthetic Workspace",
                    owner_user_id=USER_ID, created_at=datetime.now(UTC),
                ))
                await session.commit()
            async with factory() as session:
                session.add(ExternalIdentityBindingModel(
                    workspace_id=WORKSPACE_ID, issuer=ISSUER, subject=SUBJECT,
                    user_id=USER_ID, active=True, created_by_user_id=USER_ID,
                    created_at=datetime.now(UTC),
                ))
                with pytest.raises(IntegrityError):
                    await session.commit()
                await session.rollback()
        finally:
            await engine.dispose()
    asyncio.run(scenario())


def test_seed_flushes_membership_before_binding_and_commit_is_visible(tmp_path):  # noqa: E501
    async def scenario():
        engine, factory = await _factory(tmp_path / "visibility.db")
        try:
            async with factory() as session:
                async with session.begin():
                    await seed_records(session, ISSUER)
                    # A separate transaction cannot see the uncommitted seed.
                    async with factory() as observer:
                        assert await observer.get(
                            WorkspaceMembershipModel, (WORKSPACE_ID, USER_ID)
                        ) is None
            async with factory() as observer:
                membership = await observer.get(
                    WorkspaceMembershipModel, (WORKSPACE_ID, USER_ID)
                )
                binding = await observer.get(
                    ExternalIdentityBindingModel, (WORKSPACE_ID, ISSUER, SUBJECT)  # noqa: E501
                )
                assert membership is not None and membership.active
                assert binding is not None and binding.user_id == USER_ID
        finally:
            await engine.dispose()
    asyncio.run(scenario())


def test_seed_is_idempotent_and_recovers_after_partial_seed():
    async def scenario():
        engine, factory = await _factory()
        try:
            async with factory() as session:
                async with session.begin():
                    session.add(WorkspaceModel(
                        workspace_id=WORKSPACE_ID, name="F-04 Synthetic Workspace",  # noqa: E501
                        owner_user_id=USER_ID, created_at=datetime.now(UTC),
                    ))
                    await session.flush()
                    session.add(WorkspaceMembershipModel(
                        workspace_id=WORKSPACE_ID, user_id=USER_ID,
                        role=ROLE, active=True,
                    ))
            async with factory() as session:
                async with session.begin():
                    await seed_records(session, ISSUER)
            async with factory() as session:
                async with session.begin():
                    await seed_records(session, ISSUER)
            async with factory() as session:
                assert len((await session.scalars(select(ExternalIdentityBindingModel))).all()) == 1  # noqa: E501
                assert len((await session.scalars(select(WorkspaceMembershipModel))).all()) == 1  # noqa: E501
        finally:
            await engine.dispose()
    asyncio.run(scenario())


@pytest.mark.parametrize("role,active", [("VIEWER", True), (ROLE, False)])
def test_seed_rejects_incompatible_membership_without_permission_escalation(role, active):  # noqa: E501
    async def scenario():
        engine, factory = await _factory()
        try:
            async with factory() as session:
                session.add_all([
                    WorkspaceModel(
                        workspace_id=WORKSPACE_ID, name="F-04 Synthetic Workspace",  # noqa: E501
                        owner_user_id=USER_ID, created_at=datetime.now(UTC),
                    ),
                    WorkspaceMembershipModel(
                        workspace_id=WORKSPACE_ID, user_id=USER_ID,
                        role=role, active=active,
                    ),
                ])
                await session.commit()
            async with factory() as session:
                with pytest.raises(ValueError, match="membership is incompatible"):  # noqa: E501
                    await seed_records(session, ISSUER)
            async with factory() as session:
                membership = await session.get(WorkspaceMembershipModel, (WORKSPACE_ID, USER_ID))  # noqa: E501
                assert membership.role == role and membership.active is active
        finally:
            await engine.dispose()
    asyncio.run(scenario())


@pytest.mark.parametrize(
    "active,creator",
    [(False, USER_ID), (True, USER_ID + 1)],
)
def test_seed_rejects_conflicting_or_revoked_binding(active, creator):
    async def scenario():
        engine, factory = await _factory()
        try:
            async with factory() as session:
                session.add_all([
                    WorkspaceModel(
                        workspace_id=WORKSPACE_ID, name="F-04 Synthetic Workspace",  # noqa: E501
                        owner_user_id=USER_ID, created_at=datetime.now(UTC),
                    ),
                    WorkspaceMembershipModel(
                        workspace_id=WORKSPACE_ID, user_id=USER_ID,
                        role=ROLE, active=True,
                    ),
                ])
                await session.commit()
            async with factory() as session:
                session.add(ExternalIdentityBindingModel(
                    workspace_id=WORKSPACE_ID, issuer=ISSUER, subject=SUBJECT,
                    user_id=USER_ID, active=active, created_by_user_id=creator,
                    created_at=datetime.now(UTC),
                ))
                await session.commit()
            async with factory() as session:
                with pytest.raises(ValueError, match="binding is incompatible"):  # noqa: E501
                    await seed_records(session, ISSUER)
        finally:
            await engine.dispose()
    asyncio.run(scenario())


def test_binding_composite_fk_requires_same_workspace_even_for_same_user_id():
    async def scenario():
        engine, factory = await _factory()
        try:
            async with factory() as session:
                session.add_all([
                    WorkspaceModel(workspace_id="other", name="Other", owner_user_id=USER_ID, created_at=datetime.now(UTC)),  # noqa: E501
                    WorkspaceMembershipModel(workspace_id="other", user_id=USER_ID, role=ROLE, active=True),  # noqa: E501
                ])
                await session.commit()
            async with factory() as session:
                session.add(ExternalIdentityBindingModel(
                    workspace_id=WORKSPACE_ID, issuer=ISSUER, subject=SUBJECT,
                    user_id=USER_ID, active=True, created_by_user_id=USER_ID,
                    created_at=datetime.now(UTC),
                ))
                with pytest.raises(IntegrityError):
                    await session.commit()
                await session.rollback()
        finally:
            await engine.dispose()
    asyncio.run(scenario())


def test_f04_seed_uses_least_privilege_and_local_target_guard():
    _require_dev_bootstrap("1")
    with pytest.raises(RuntimeError):
        _require_dev_bootstrap(None)
    assert Permission.SETTINGS_WRITE in permissions_for_role(
        WorkspaceRole(ROLE)
    )
    membership = WorkspaceMembership(
        WORKSPACE_ID, USER_ID, WorkspaceRole(ROLE), active=True
    )
    decision = authorize_principal(
        principal=AuthenticatedPrincipal(WORKSPACE_ID, USER_ID),
        membership=membership,
        permission=Permission.SETTINGS_WRITE,
    )
    assert decision.granted is True
    viewer_decision = authorize_principal(
        principal=AuthenticatedPrincipal(WORKSPACE_ID, USER_ID),
        membership=WorkspaceMembership(
            WORKSPACE_ID, USER_ID, WorkspaceRole.VIEWER, active=True
        ),
        permission=Permission.SETTINGS_WRITE,
    )
    assert viewer_decision.granted is False
    _require_local_test_target(
        "postgresql+asyncpg://nexus_f04:synthetic@127.0.0.1:15439/nexus_f04", ISSUER  # noqa: E501
    )
    with pytest.raises(RuntimeError):
        _require_local_test_target(
            "postgresql+asyncpg://user:secret@example.com/db", ISSUER
        )
