"""Repeat the Phase 14 synthetic FVG case against disposable databases."""

from __future__ import annotations

import argparse
import asyncio
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from threading import Event
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import create_async_engine

from scripts.phase14_fvg_replay import run_replay


_PROJECT = Path(__file__).resolve().parents[1]
_DATABASE_HOSTS = {"nexus-fvg-db", "127.0.0.1"}
_CONTROL_DATABASE = "nexus_fvg_control"
_DATABASE_USER = "nexus_fvg"


def control_database_url() -> URL:
    raw_url = os.environ.get("NEXUS_PHASE14_FVG_DATABASE_URL")
    if not raw_url:
        raise ValueError("set the Phase 14 replay database URL")
    url = make_url(raw_url)
    if (
        url.drivername != "postgresql+asyncpg"
        or url.host not in _DATABASE_HOSTS
        or url.database != _CONTROL_DATABASE
        or url.username != _DATABASE_USER
        or url.query
    ):
        raise ValueError(
            "a dedicated Phase 14 replay control database is required"
        )
    password = os.environ.get("NEXUS_PHASE14_FVG_DB_PASSWORD")
    return url.set(password=password) if password else url


async def _control_statement(url: URL, statement: str) -> None:
    engine = create_async_engine(url, isolation_level="AUTOCOMMIT")
    try:
        async with engine.connect() as connection:
            await connection.execute(text(statement))
    finally:
        await engine.dispose()


def run_cycle(control_url: URL) -> dict[str, object]:
    database = "nexus_fvg_" + uuid4().hex
    asyncio.run(
        _control_statement(control_url, f'CREATE DATABASE "{database}"')
    )
    try:
        url = control_url.set(database=database).render_as_string(
            hide_password=False,
        )
        subprocess.run(
            [sys.executable, "-B", "-m", "alembic", "upgrade", "head"],
            cwd=_PROJECT,
            env={**os.environ, "NEXUS_DATABASE_URL": url},
            check=True,
        )
        result = asyncio.run(run_replay(url))
    finally:
        asyncio.run(
            _control_statement(
                control_url,
                f'DROP DATABASE "{database}"',
            )
        )
    return {
        **result,
        "status": "PASS",
        "test_database_removed": True,
        "recorded_at": datetime.now(UTC).isoformat(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--cycles", type=int, default=1, help="0 runs continuously"
    )
    parser.add_argument("--interval-seconds", type=int, default=60)
    options = parser.parse_args()
    if (
        options.cycles < 0
        or options.interval_seconds < 0
        or (options.cycles == 0 and options.interval_seconds == 0)
    ):
        parser.error("continuous replay requires a positive interval")
    control_url = control_database_url()
    stop = Event()
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    count = 0
    while not stop.is_set():
        result = run_cycle(control_url)
        count += 1
        print(
            json.dumps({"cycle": count, **result}, sort_keys=True), flush=True
        )
        if count == options.cycles:
            break
        stop.wait(options.interval_seconds)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
