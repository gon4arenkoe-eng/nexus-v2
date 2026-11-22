"""Verify identity migrations only inside an owned disposable replay database."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.engine import URL
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

from scripts.phase14_fvg_runtime import control_database_url, _control_statement


ROOT = Path(__file__).resolve().parents[1]
BEFORE = "f2c4e6a8b013"
AFTER = "f5a7c9e1b304"


def migrate(url: URL, action: str, target: str) -> None:
    subprocess.run(
        [sys.executable, "-B", "-m", "alembic", action, target],
        cwd=ROOT, check=True,
        env={**os.environ, "NEXUS_DATABASE_URL": url.render_as_string(hide_password=False)},
    )


async def seed(url: URL) -> None:
    engine = create_async_engine(url)
    try:
        async with engine.begin() as connection:
            assert await connection.scalar(text("SELECT version_num FROM alembic_version")) == BEFORE
            await connection.execute(text(
                "INSERT INTO workspaces VALUES ('auth-replay', 'Auth replay', 1, CURRENT_TIMESTAMP)"
            ))
            await connection.execute(text(
                "INSERT INTO workspace_memberships VALUES ('auth-replay', 1, 'OWNER', true)"
            ))
    finally:
        await engine.dispose()


async def verify(url: URL, *, migrated: bool, bindings: int = 0) -> None:
    engine = create_async_engine(url)
    try:
        async with engine.connect() as connection:
            assert await connection.scalar(text("SELECT version_num FROM alembic_version")) == (AFTER if migrated else BEFORE)
            assert await connection.scalar(text("SELECT COUNT(*) FROM workspaces WHERE workspace_id='auth-replay'")) == 1
            assert await connection.scalar(text("SELECT COUNT(*) FROM workspace_memberships WHERE workspace_id='auth-replay' AND user_id=1 AND active=true")) == 1
            if migrated:
                assert await connection.scalar(text("SELECT COUNT(*) FROM external_identity_bindings")) == bindings
                assert await connection.scalar(text("SELECT COUNT(*) FROM external_identity_binding_audit")) == 0
            else:
                assert await connection.scalar(text("SELECT to_regclass('external_identity_bindings')")) is None
        if migrated and bindings == 0:
            statement = text(
                "INSERT INTO external_identity_bindings "
                "(workspace_id, issuer, subject, user_id, active, created_by_user_id, created_at) "
                "VALUES (:workspace, 'https://identity.example.test', :subject, 1, true, 1, CURRENT_TIMESTAMP)"
            )
            async with engine.begin() as connection:
                await connection.execute(statement, {"workspace": "auth-replay", "subject": "first"})
            for workspace, subject, expected in [
                ("auth-replay", "second", "23505"),
                ("another-tenant", "first", "23503"),
            ]:
                try:
                    async with engine.begin() as connection:
                        await connection.execute(statement, {"workspace": workspace, "subject": subject})
                except IntegrityError as error:
                    assert getattr(error.orig, "sqlstate", None) == expected
                else:
                    raise AssertionError("identity isolation constraint did not reject the insert")
    finally:
        await engine.dispose()


def main() -> int:
    # Reuse the existing strict, replay-only host/user/control-database guard.
    control = control_database_url()
    database = "nexus_auth_" + uuid4().hex
    url = control.set(database=database)
    asyncio.run(_control_statement(control, f'CREATE DATABASE "{database}"'))
    try:
        migrate(url, "upgrade", BEFORE)
        asyncio.run(seed(url))
        migrate(url, "upgrade", AFTER)
        asyncio.run(verify(url, migrated=True))
        # A fresh engine/connection proves the binding survived disposal.
        asyncio.run(verify(url, migrated=True, bindings=1))
        migrate(url, "downgrade", BEFORE)
        asyncio.run(verify(url, migrated=False))
        migrate(url, "upgrade", AFTER)
        migrate(url, "upgrade", AFTER)
        asyncio.run(verify(url, migrated=True))
    finally:
        asyncio.run(_control_statement(control, f'DROP DATABASE "{database}"'))
    print(json.dumps({
        "status": "PASS", "before_schema": BEFORE, "after_schema": AFTER,
        "upgrade_downgrade_reupgrade": "PASS", "existing_membership_preserved": True,
        "unique_active_binding": "PASS", "tenant_foreign_key": "PASS",
        "persisted_binding_readback": "PASS", "test_database_removed": True,
        "production_authority": False,
    }, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
