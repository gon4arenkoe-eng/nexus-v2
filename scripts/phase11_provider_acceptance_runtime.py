"""Off-production real-provider acceptance; never build on the runtime host."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.request import urlopen

from scripts.phase11_provider_fixture import BASE, ISSUER, realm_document, seed_pair
from scripts.phase11_f04_oidc_e2e import E2ECheckFailure
from scripts.seed_phase11_f04_e2e import _require_local_test_target

ROOT = Path(__file__).resolve().parents[1]


def wait_http(url: str, process=None) -> None:
    deadline = time.monotonic() + 150
    while time.monotonic() < deadline:
        if process is not None and process.poll() is not None:
            raise RuntimeError("Acceptance service stopped")
        try:
            with urlopen(url, timeout=2) as response:
                if response.status == 200:
                    return
        except (HTTPError, URLError, TimeoutError, ConnectionError):
            pass
        time.sleep(0.5)
    raise RuntimeError("Acceptance service readiness timeout")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--native-keycloak", type=Path)
    parser.add_argument("--evidence-dir", type=Path, required=True)
    args = parser.parse_args()
    if not args.native_keycloak and os.environ.get("GITHUB_ACTIONS") != "true":
        raise RuntimeError("Container builds are restricted to GitHub CI")
    for port in (18082, 18090):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", port))
    args.evidence_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    password = os.environ["NEXUS_F04_DB_PASSWORD"]
    kc_password = os.environ["NEXUS_F04_KC_DB_PASSWORD"]
    if not password.isalnum() or not kc_password.isalnum():
        raise ValueError("Acceptance database passwords must be alphanumeric")
    database = "postgresql+asyncpg://nexus_f04:" + password + (
        "@127.0.0.1:15439/nexus_f04"
    )
    _require_local_test_target(database, ISSUER)
    environment = dict(os.environ)
    environment.update({
        "NEXUS_DATABASE_URL": database, "NEXUS_V2_DATABASE_URL": database,
        "NEXUS_OIDC_ISSUER": ISSUER,
        "NEXUS_OIDC_CLIENT_ID": "nexus-control-plane",
        "NEXUS_OIDC_AUDIENCE": "nexus-control-plane",
        "NEXUS_OIDC_JWKS_URI": ISSUER + "/protocol/openid-connect/certs",
        "NEXUS_BFF_REDIRECT_URI": BASE + "/auth/callback",
        "NEXUS_BFF_COOKIE_SECURE": "false",
        "NEXUS_CONTROL_PLANE_HOST": "127.0.0.1",
        "NEXUS_CONTROL_PLANE_PORT": "18082",
        "NEXUS_F04_ENABLE_DEV_BOOTSTRAP": "1", "NEXUS_F04_BASE_URL": BASE,
        "NEXUS_F04_TEST_USERNAME": "nexus-e2e-user",
        "NEXUS_F04_TEST_PASSWORD": secrets.token_hex(24),
        "NEXUS_F04_OTHER_PASSWORD": secrets.token_hex(24),
        "NO_PROXY": "127.0.0.1,localhost",
    })
    container = None
    keycloak = None
    backend = None
    stage = "prepare"
    passed = False
    clean = True
    with tempfile.TemporaryDirectory(prefix="nexus-provider-") as temporary:
        folder = Path(temporary)
        environment["NEXUS_BFF_SESSION_DB"] = str(folder / "sessions.sqlite")
        realm = folder / "nexus-local-realm.json"
        realm.write_text(json.dumps(realm_document(
            environment["NEXUS_F04_TEST_PASSWORD"],
            environment["NEXUS_F04_OTHER_PASSWORD"],
        )))
        realm.chmod(0o644)
        kc_environment = {
            "KC_DB": "postgres",
            "KC_DB_URL": "jdbc:postgresql://127.0.0.1:"
                         + ("15439" if args.native_keycloak else "15440")
                         + "/keycloak_f04",
            "KC_DB_USERNAME": "keycloak_f04", "KC_DB_PASSWORD": kc_password,
            "KC_BOOTSTRAP_ADMIN_USERNAME": "local-admin",
            "KC_BOOTSTRAP_ADMIN_PASSWORD": secrets.token_hex(24),
            "JAVA_OPTS_KC_HEAP": "-Xms128m -Xmx512m",
        }
        arguments = [
            "start", "--optimized", "--http-enabled=true", "--http-port=18090",
            "--http-host=127.0.0.1", "--hostname=http://127.0.0.1:18090",
            "--hostname-strict=false", "--import-realm",
        ]
        with (args.evidence_dir / "provider.log").open("w") as provider_log, (
            args.evidence_dir / "backend.log"
        ).open("w") as backend_log:
            try:
                stage = "provider-start"
                if args.native_keycloak:
                    home = args.native_keycloak.resolve()
                    imports = home / "data/import"
                    imports.mkdir(parents=True, exist_ok=True)
                    imported_realm = imports / "nexus-local-realm.json"
                    imported_realm.write_text(realm.read_text())
                    imported_realm.chmod(0o600)
                    native_env = {**environment, **kc_environment}
                    subprocess.run(
                        [str(home / "bin/kc.sh"), "build", "--db=postgres"],
                        env=native_env, check=True, stdout=provider_log,
                        stderr=subprocess.STDOUT, timeout=150,
                    )
                    keycloak = subprocess.Popen(
                        [str(home / "bin/kc.sh"), *arguments],
                        env=native_env, stdout=provider_log, stderr=subprocess.STDOUT,
                    )
                else:
                    subprocess.run(
                        ["docker", "build", "--file", "infra/containers/Dockerfile.keycloak",
                         "--tag", "nexus-keycloak-acceptance", "."],
                        cwd=ROOT, check=True, stdout=provider_log,
                        stderr=subprocess.STDOUT, timeout=240,
                    )
                    env_file = folder / "provider.env"
                    env_file.write_text("".join(k + "=" + v + "\n"
                                                for k, v in kc_environment.items()))
                    env_file.chmod(0o600)
                    container = "nexus-provider-acceptance-" + secrets.token_hex(6)
                    subprocess.run(
                        ["docker", "run", "-d", "--name", container,
                         "--network", "host", "--env-file", str(env_file),
                         "--mount", "type=bind,source=" + str(realm)
                         + ",target=/opt/keycloak/data/import/nexus-local-realm.json,readonly",
                         "nexus-keycloak-acceptance", *arguments],
                        check=True, stdout=provider_log, stderr=subprocess.STDOUT,
                    )
                wait_http(ISSUER + "/.well-known/openid-configuration", keycloak)
                stage = "schema-and-fixture"
                subprocess.run(
                    [sys.executable, "-m", "alembic", "upgrade", "head"],
                    cwd=ROOT, env=environment, check=True, stdout=backend_log,
                    stderr=subprocess.STDOUT, timeout=45,
                )
                os.environ.update(environment)
                asyncio.run(seed_pair())
                stage = "panel-start"
                backend = subprocess.Popen(
                    [sys.executable, "-m", "scripts.control_plane_readonly_runtime"],
                    cwd=ROOT, env=environment, stdout=backend_log, stderr=subprocess.STDOUT,
                )
                wait_http(BASE + "/", backend)
                stage = "workspace-acceptance"
                from scripts.phase11_f04_oidc_e2e import main as workspace_checks
                workspace_checks()
                stage = "real-provider-logout-and-tenant-isolation"
                from scripts.phase11_provider_logout_replay import main as session_checks
                session_checks()
                passed = True
            except Exception as exc:
                details = {"status": "FAIL", "stage": stage,
                           "error": type(exc).__name__}
                if isinstance(exc, E2ECheckFailure):
                    details["failed_check"] = exc.label
                print(json.dumps(details), flush=True)
            finally:
                for process in (backend, keycloak):
                    if process is not None:
                        process.terminate()
                        try:
                            process.wait(timeout=15)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait(timeout=5)
                            clean = False
                if container is not None:
                    result = subprocess.run(
                        ["docker", "rm", "-f", container],
                        capture_output=True, timeout=25,
                    )
                    clean = clean and result.returncode == 0
                if args.native_keycloak:
                    (args.native_keycloak / "data/import/nexus-local-realm.json").unlink(
                        missing_ok=True
                    )
    evidence = {"real_provider": "KEYCLOAK_26_0_7", "passed": passed,
                "cleanup": clean, "production_authority": False,
                "real_exchange_writes": 0, "last_stage": stage}
    (args.evidence_dir / "acceptance.json").write_text(json.dumps(evidence, indent=2) + "\n")
    print("AUTH_PROVIDER_ACCEPTANCE=" + ("PASS" if passed and clean else "FAIL"), flush=True)
    return 0 if passed and clean else 1


if __name__ == "__main__":
    raise SystemExit(main())
