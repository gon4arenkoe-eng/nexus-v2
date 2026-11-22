from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from http.client import HTTPConnection
import json
from pathlib import Path
import threading
from typing import Any, cast

import jwt
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from cryptography.hazmat.primitives.asymmetric import rsa

import infra.persistence.models  # noqa: F401
from infra.persistence.base import PersistenceBase
from infra.persistence.models.control_plane import (
    UserWorkspaceModel,
    WorkspaceLayoutVersionModel,
)
from infra.persistence.models.platform_security import (
    ExternalIdentityBindingModel,
    WorkspaceMembershipModel,
)
from apps.core.application.oidc_jwks_verifier import OidcJwksIdentityVerifier
from apps.core.application.request_identity_verifier import (
    PyJWTRequestIdentityVerifier,
)
import scripts.control_plane_readonly_runtime as runtime


pytest.importorskip("aiosqlite")

_SIGNING_KEY = "local-integration-test-key-only-12345678901234567890"


def _token(workspace_id: str, user_id: int) -> str:
    return jwt.encode(
        {
            "workspace_id": workspace_id,
            "user_id": user_id,
            "exp": datetime.now(UTC) + timedelta(minutes=5),
        },
        _SIGNING_KEY,
        algorithm="HS256",
    )


async def _prepare_database(database_url: str) -> None:
    engine = create_async_engine(database_url)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(PersistenceBase.metadata.create_all)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as session:
            session.add_all(
                [
                    WorkspaceMembershipModel(
                        workspace_id="ws-a",
                        user_id=7,
                        role="VIEWER",
                        active=True,
                    ),
                    WorkspaceMembershipModel(
                        workspace_id="ws-a",
                        user_id=8,
                        role="ADMIN",
                        active=False,
                    ),
                    WorkspaceMembershipModel(
                        workspace_id="ws-b",
                        user_id=7,
                        role="ADMIN",
                        active=True,
                    ),
                    WorkspaceMembershipModel(
                        workspace_id="ws-a",
                        user_id=9,
                        role="ADMIN",
                        active=True,
                    ),
                ]
            )
            for tenant_id, user_id, workspace_id in (
                ("ws-a", 7, "owned-by-seven"),
                ("ws-a", 8, "owned-by-eight"),
                ("ws-b", 7, "same-user-other-tenant"),
            ):
                now = datetime.now(UTC)
                session.add(
                    UserWorkspaceModel(
                        tenant_workspace_id=tenant_id,
                        user_workspace_id=workspace_id,
                        user_id=user_id,
                        name=workspace_id,
                        locale="en",
                        theme="dark",
                        active_layout_version=1,
                        created_at=now,
                        updated_at=now,
                    )
                )
                session.add(
                    WorkspaceLayoutVersionModel(
                        tenant_workspace_id=tenant_id,
                        user_workspace_id=workspace_id,
                        version=1,
                        user_id=user_id,
                        layout_json="[]",
                        source_version=None,
                        created_at=now,
                    )
                )
            await session.commit()
    finally:
        await engine.dispose()


def test_real_http_jwt_database_membership_and_workspace_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "http-security.sqlite3"
    database_url = "sqlite+aiosqlite:///" + db_path.as_posix()
    asyncio.run(_prepare_database(database_url))
    monkeypatch.setenv("NEXUS_V2_DATABASE_URL", database_url)

    verifier = PyJWTRequestIdentityVerifier(
        verification_key=_SIGNING_KEY,
        algorithms=("HS256",),
        issuer=None,
        audience=None,
    )
    server = runtime.ControlPlaneHTTPServer(
        ("127.0.0.1", 0),
        runtime.ControlPlaneHandler,
        request_identity_verifier=verifier,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = cast(tuple[str, int], server.server_address)

        def get_workspaces(
            token: str | None,
        ) -> tuple[int, Any]:
            connection = HTTPConnection(host, port, timeout=4)
            headers = (
                {}
                if token is None
                else {"Authorization": f"Bearer {token}"}
            )
            connection.request(
                "GET", "/api/v2/control-plane/workspaces", headers=headers
            )
            response = connection.getresponse()
            result = json.loads(response.read())
            status = response.status
            connection.close()
            return status, result

        status, result = get_workspaces(_token("ws-a", 7))
        assert status == 200
        assert [item["id"] for item in result] == ["owned-by-seven"]

        connection = HTTPConnection(host, port, timeout=4)
        connection.request(
            "GET",
            "/api/v2/control-plane/workspaces?user_id=8&workspace_id=ws-b",
            headers={"Authorization": f"Bearer {_token('ws-a', 7)}"},
        )
        response = connection.getresponse()
        query_spoof_result = json.loads(response.read())
        assert response.status == 200
        assert [item["id"] for item in query_spoof_result] == [
            "owned-by-seven"
        ]
        connection.close()

        assert get_workspaces(None)[0] == 401
        assert get_workspaces("garbage")[0] == 401
        assert get_workspaces(_token("ws-a", 8))[0] == 403
        assert get_workspaces(_token("unknown", 7))[0] == 403

        connection = HTTPConnection(host, port, timeout=4)
        body = json.dumps(
            {
                "name": "Admin owned workspace",
                "locale": "en",
                "theme": "dark",
                "workspaceId": "ws-b",
                "userId": 7,
            }
        )
        connection.request(
            "POST",
            "/api/v2/control-plane/workspaces",
            body=body,
            headers={
                "Authorization": f"Bearer {_token('ws-a', 9)}",
                "Content-Type": "application/json",
            },
        )
        response = connection.getresponse()
        created_workspace = json.loads(response.read())
        assert response.status == 201
        connection.close()
        status, workspaces = get_workspaces(_token("ws-a", 9))
        assert status == 200
        assert len(workspaces) == 1
        assert workspaces[0]["name"] == "Admin owned workspace"

        for workspace_id, expected_status in (
            ("owned-by-seven", 404),
            (created_workspace["id"], 200),
        ):
            connection = HTTPConnection(host, port, timeout=4)
            save_body = json.dumps(
                {
                    "workspaceId": workspace_id,
                    "baseVersion": 1,
                    "userId": 7,
                    "workspaceTenantId": "ws-b",
                    "widgets": [],
                }
            )
            connection.request(
                "POST",
                "/api/v2/control-plane/workspaces/save",
                body=save_body,
                headers={
                    "Authorization": f"Bearer {_token('ws-a', 9)}",
                    "Content-Type": "application/json",
                },
            )
            response = connection.getresponse()
            response.read()
            assert response.status == expected_status
            connection.close()

        with ThreadPoolExecutor(max_workers=2) as executor:
            user_seven, user_nine = executor.map(
                get_workspaces,
                (_token("ws-a", 7), _token("ws-a", 9)),
            )
        assert user_seven[0] == user_nine[0] == 200
        assert [item["id"] for item in user_seven[1]] == ["owned-by-seven"]
        assert [item["name"] for item in user_nine[1]] == [
            "Admin owned workspace"
        ]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def test_oidc_identity_binding_workspace_selector_and_active_membership(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "oidc-binding.sqlite3"
    database_url = "sqlite+aiosqlite:///" + db_path.as_posix()
    asyncio.run(_prepare_database(database_url))
    monkeypatch.setenv("NEXUS_V2_DATABASE_URL", database_url)
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    issuer = "https://id.example.test/realms/nexus"
    audience = "nexus-control-plane"
    now = datetime.now(UTC)
    token = jwt.encode(
        {
            "iss": issuer,
            "sub": "opaque-subject",
            "aud": audience,
            "iat": now,
            "exp": now + timedelta(minutes=5),
        },
        private,
        algorithm="RS256",
        headers={"kid": "test-key"},
    )

    class TestJwks:
        def get_signing_key_from_jwt(self, _token: str) -> object:
            return type("SigningKey", (), {"key": private.public_key()})()

    monkeypatch.setattr(
        "apps.core.application.oidc_jwks_verifier.jwt.PyJWKClient",
        lambda *args, **kwargs: TestJwks(),
    )

    async def add_binding() -> None:
        engine = create_async_engine(database_url)
        try:
            factory = async_sessionmaker(engine, expire_on_commit=False)
            async with factory() as session:
                session.add(ExternalIdentityBindingModel(
                    workspace_id="ws-a", issuer=issuer,
                    subject="opaque-subject", user_id=7, active=True,
                    created_by_user_id=9, created_at=now,
                ))
                await session.commit()
        finally:
            await engine.dispose()

    asyncio.run(add_binding())
    verifier = OidcJwksIdentityVerifier(
        issuer=issuer,
        audience=audience,
        jwks_uri=f"{issuer}/protocol/openid-connect/certs",
    )
    server = runtime.ControlPlaneHTTPServer(
        ("127.0.0.1", 0), runtime.ControlPlaneHandler,
        request_identity_verifier=verifier,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = cast(tuple[str, int], server.server_address)
        connection = HTTPConnection(host, port, timeout=4)
        connection.request(
            "GET", "/api/v2/control-plane/workspaces?workspace_id=ws-b",
            headers={
                "Authorization": f"Bearer {token}",
                "X-Nexus-Workspace": "ws-a",
            },
        )
        response = connection.getresponse()
        assert response.status == 200
        assert json.loads(response.read()) == [
            {"id": "owned-by-seven", "name": "owned-by-seven",
             "locale": "en", "theme": "dark",
             "activeLayoutVersion": 1, "widgets": []}
        ]
        connection.close()

        connection = HTTPConnection(host, port, timeout=4)
        connection.request(
            "GET", "/api/v2/control-plane/workspaces",
            headers={
                "Authorization": f"Bearer {token}",
                "X-Nexus-Workspace": "ws-b",
            },
        )
        response = connection.getresponse()
        assert response.status == 401
        response.read()
        connection.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def test_database_authorization_failure_is_not_fail_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "missing-schema.sqlite3"
    database_url = "sqlite+aiosqlite:///" + db_path.as_posix()
    monkeypatch.setenv("NEXUS_V2_DATABASE_URL", database_url)
    verifier = PyJWTRequestIdentityVerifier(
        verification_key=_SIGNING_KEY,
        algorithms=("HS256",),
    )
    server = runtime.ControlPlaneHTTPServer(
        ("127.0.0.1", 0),
        runtime.ControlPlaneHandler,
        request_identity_verifier=verifier,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = cast(tuple[str, int], server.server_address)
        connection = HTTPConnection(host, port, timeout=4)
        connection.request(
            "GET",
            "/api/v2/control-plane/workspaces",
            headers={"Authorization": f"Bearer {_token('ws-a', 7)}"},
        )
        response = connection.getresponse()
        assert response.status == 503
        connection.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
