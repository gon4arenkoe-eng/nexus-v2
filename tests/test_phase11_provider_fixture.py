from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest

from infra.persistence.models.platform_security import (
    ExternalIdentityBindingModel,
    WorkspaceModel,
)
from infra.persistence.repositories.platform_security import PlatformSecurityRepository
from packages.contracts.security import WorkspaceMembership, WorkspaceRole
from scripts.phase11_provider_fixture import (
    ISSUER, OTHER_SUBJECT, OTHER_USER, OTHER_WORKSPACE,
    realm_document, seed_pair_records,
)
from tests.test_phase11_f04_seed import _factory


def test_two_tenants_keep_separate_persistent_identity_bindings():
    async def scenario():
        engine, factory = await _factory()
        try:
            for _ in range(2):
                async with factory() as session, session.begin():
                    await seed_pair_records(session, ISSUER)
            async with factory() as session:
                other = await session.get(ExternalIdentityBindingModel,
                                          (OTHER_WORKSPACE, ISSUER, OTHER_SUBJECT))
                first = await session.get(ExternalIdentityBindingModel,
                                          ("f04-local-workspace", ISSUER,
                                           "nexus-e2e-subject-0001"))
                assert first.user_id == 70001 and other.user_id == OTHER_USER
                assert await session.get(ExternalIdentityBindingModel,
                                         (OTHER_WORKSPACE, ISSUER,
                                          "nexus-e2e-subject-0001")) is None
        finally:
            await engine.dispose()
    asyncio.run(scenario())


def test_other_tenant_conflict_rolls_back_instead_of_escalating_role():
    async def scenario():
        engine, factory = await _factory()
        try:
            async with factory() as session, session.begin():
                session.add(WorkspaceModel(
                    workspace_id=OTHER_WORKSPACE, name="F-04 Other Synthetic Workspace",
                    owner_user_id=OTHER_USER, created_at=datetime.now(UTC),
                ))
                await session.flush()
                await PlatformSecurityRepository(session).put_membership(
                    WorkspaceMembership(workspace_id=OTHER_WORKSPACE,
                                        user_id=OTHER_USER,
                                        role=WorkspaceRole.VIEWER, active=True)
                )
            with pytest.raises(ValueError, match="membership is incompatible"):
                async with factory() as session, session.begin():
                    await seed_pair_records(session, ISSUER)
            async with factory() as session:
                member = await PlatformSecurityRepository(session).get_membership(
                    workspace_id=OTHER_WORKSPACE, user_id=OTHER_USER,
                )
                assert member.role == WorkspaceRole.VIEWER
                assert await session.get(WorkspaceModel, "f04-local-workspace") is None
        finally:
            await engine.dispose()
    asyncio.run(scenario())


def test_realm_contains_only_generated_synthetic_accounts():
    first, other = "a" * 48, "b" * 48
    realm = realm_document(first, other)
    assert realm["realm"] == "nexus-local"
    assert not realm["registrationAllowed"]
    assert not realm["clients"][0]["directAccessGrantsEnabled"]
    assert realm["clients"][0]["attributes"]["pkce.code.challenge.method"] == "S256"
    assert [x["credentials"][0]["value"] for x in realm["users"]] == [first, other]
    assert len({x["id"] for x in realm["users"]}) == 2
    with pytest.raises(ValueError):
        realm_document("short", other)


@pytest.mark.parametrize("payload", [{}, {"name": ""}, {"name": 123}])
def test_invalid_template_request_reports_client_error_before_database(payload):
    from infra.persistence.application.control_plane_workspace import (
        WorkspaceTemplateCreateInvalid, create_workspace_from_curated_template,
    )

    def forbidden_factory():
        raise AssertionError("Malformed input must not access persistence")

    async def scenario():
        with pytest.raises(WorkspaceTemplateCreateInvalid):
            await create_workspace_from_curated_template(
                session_factory=forbidden_factory, tenant_workspace_id="tenant-a",
                user_id=70001, payload=payload, created_at=datetime.now(UTC),
            )
    asyncio.run(scenario())


@pytest.mark.parametrize("kind", ["restore", "context"])
def test_missing_layout_request_fields_are_client_errors(kind):
    import infra.persistence.application.control_plane_workspace as service

    def forbidden_factory():
        raise AssertionError("Malformed input must not access persistence")

    async def scenario():
        values = dict(session_factory=forbidden_factory,
                      tenant_workspace_id="tenant-a", user_id=70001, payload={})
        if kind == "restore":
            with pytest.raises(service.WorkspaceRestoreInvalid):
                await service.restore_workspace_layout(
                    **values, created_at=datetime.now(UTC),
                )
        else:
            with pytest.raises(service.WorkspaceContextInvalid):
                await service.publish_workspace_context(**values)
    asyncio.run(scenario())
