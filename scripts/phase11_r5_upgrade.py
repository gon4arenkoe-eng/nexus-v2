"""Coordinated image upgrade for the isolated Phase 11 r5 installation."""

from __future__ import annotations

import argparse
from datetime import UTC, datetime
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import socket
import tempfile

HOME = Path("/home/nexus")
PANEL = "nexus-phase11-panel"
OBSERVER = "nexus-phase11-vst-observer"
PREVIOUS = {
    "commit": "63495b14cf43e5a48f1fb7d9ba4f7e361bf46408",
    "application": "ghcr.io/gon4arenkoe-eng/nexus-v2@sha256:"
    "ce084ec8dad3e17df3bfd669cbb945228b9b14086c68d9480bbf55427233552a",
    "keycloak": "ghcr.io/gon4arenkoe-eng/nexus-v2@sha256:"
    "41abcfd23ac5ddfb0f2165d238f2220c69be9d4da6e77d9ac8d9b1f23381176e",
}
PANEL_HELPER = "25ac04531466e23a85407e7d3b17ab09cd36c2c0586a3095ecc6a0582e3de221"
OBSERVER_HELPER = "2f2f9ff9ecca5ac8dcc8d271ed1b8d1d63a12c1f25e5663d7e5d3075e820b094"
OBSERVER_POLICY = "60d5ab8b5ba04db69e0c930c6cee3de519001b44959b514a4691ed6e729b7746"
OBSERVER_CHECKS = "1defa0abd6bd1a276e31c1723ef60486f0ef2aa5946e5ee371daac0aaa2bbe57"
BACKUP_PREFIX = ".nexus-phase11-r5-upgrade-"
FILES = {
    PANEL: ("owner.json", "compose.json", "verification.json"),
    OBSERVER: (
        "owner.json", "compose.json", "observer.env", "observer-policy.json",
        "server_observer_install.py", "verification.json",
    ),
}
UP = ("up", "-d", "--no-deps", "--no-build", "--pull", "never")


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def encoded(value):
    return (json.dumps(value, indent=2) + "\n").encode("utf-8")


def read_file(path):
    require(not path.is_symlink() and path.is_file(), "INSTALLATION_FILE_INVALID")
    return path.read_bytes()


def pinned_file(path, expected):
    content = read_file(path)
    require(sha(content) == expected, "R5_PACKAGE_FILE_CHANGED")
    return content


def atomic_write(path, content, mode):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        staged = Path(stream.name)
        try:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
            os.chmod(staged, mode)
            os.replace(staged, path)
        finally:
            staged.unlink(missing_ok=True)


def file_mode(path):
    return path.stat().st_mode & 0o777


def read_state(root):
    return {
        f"{directory}/{name}": (read_file(root / directory / name), file_mode(root / directory / name))
        for directory, names in FILES.items()
        for name in names
    }


def write_state(root, state):
    for name, (content, mode) in state.items():
        atomic_write(root / name, content, mode)


def save_backup(root, old, candidate):
    backup = Path(tempfile.mkdtemp(prefix=BACKUP_PREFIX, dir=root))
    for directory in FILES:
        (backup / directory).mkdir(mode=0o700)
    index = {}
    for name, (content, mode) in old.items():
        atomic_write(backup / name, content, 0o600)
        index[name] = {"mode": mode, "sha256": sha(content)}
    atomic_write(backup / "journal.json", encoded({
        "status": "PREPARED", "previous": PREVIOUS, "candidate": candidate, "files": index,
    }), 0o600)
    return backup


def update_journal(backup, status):
    path = backup / "journal.json"
    journal = json.loads(read_file(path))
    journal["status"] = status
    atomic_write(path, encoded(journal), 0o600)


def read_backup(root, backup):
    require(backup.parent == root and backup.name.startswith(BACKUP_PREFIX),
            "BACKUP_OUTSIDE_INSTALLATION")
    check_private(backup)
    for directory in FILES:
        check_private(backup / directory)
    journal = json.loads(read_file(backup / "journal.json"))
    expected = {f"{directory}/{name}" for directory, names in FILES.items() for name in names}
    require(journal["previous"] == PREVIOUS and set(journal["files"]) == expected,
            "BACKUP_IDENTITY_CHANGED")
    files = {}
    for name, details in journal["files"].items():
        value = read_file(backup / name)
        mode = details["mode"]
        allowed_modes = {0o600, 0o644, 0o700}
        require(file_mode(backup / name) == 0o600 and mode in allowed_modes
                and sha(value) == details["sha256"], "BACKUP_FILE_CHANGED")
        files[name] = (value, mode)
    require(sha(files[f"{OBSERVER}/observer-policy.json"][0]) == OBSERVER_POLICY
            and sha(files[f"{OBSERVER}/server_observer_install.py"][0]) == OBSERVER_HELPER
            and json.loads(files[f"{PANEL}/owner.json"][0])["images"] == PREVIOUS,
            "BACKUP_IS_NOT_THE_PINNED_R5_INSTALLATION")
    return files, journal["candidate"]


def check_private(path):
    require(not path.is_symlink() and path.is_dir()
            and path.stat().st_uid == os.getuid() and file_mode(path) & 0o077 == 0,
            "INSTALLATION_DIRECTORY_NOT_PRIVATE")


def stage_update(old, candidate, panel, observer):
    panel_owner = json.loads(old[f"{PANEL}/owner.json"][0])
    observer_owner = json.loads(old[f"{OBSERVER}/owner.json"][0])
    old_policy = json.loads(old[f"{OBSERVER}/observer-policy.json"][0])
    env = old[f"{OBSERVER}/observer.env"][0]
    expected_line = b"NEXUS_OBSERVER_POLICY_JSON=" + json.dumps(
        old_policy, separators=(",", ":")
    ).encode("utf-8") + b"\n"
    require(env.splitlines(keepends=True).count(expected_line) == 1,
            "OBSERVER_POLICY_ENVIRONMENT_MISMATCH")
    policy = dict(old_policy, commit=candidate["commit"], application_image=candidate["application"])
    policy_file = encoded(policy)
    changed_digest = sha(policy_file)
    env = env.replace(expected_line, b"NEXUS_OBSERVER_POLICY_JSON=" + json.dumps(
        policy, separators=(",", ":")
    ).encode("utf-8") + b"\n", 1)
    helper = old[f"{OBSERVER}/server_observer_install.py"][0]
    require(helper.count(OBSERVER_POLICY.encode("ascii")) == 1, "OBSERVER_HELPER_LAYOUT_CHANGED")
    helper = helper.replace(OBSERVER_POLICY.encode("ascii"), changed_digest.encode("ascii"), 1)

    return {
        f"{PANEL}/owner.json": (encoded(dict(panel_owner, images=candidate)), 0o600),
        f"{PANEL}/compose.json": (encoded(panel["compose_document"](candidate)), 0o600),
        f"{OBSERVER}/owner.json": (encoded(dict(
            observer_owner, image=candidate["application"], policy_sha256=changed_digest,
            environment_sha256=sha(env),
        )), 0o600),
        f"{OBSERVER}/compose.json": (encoded(observer["compose_document"](candidate["application"])), 0o600),
        f"{OBSERVER}/observer.env": (env, 0o600),
        f"{OBSERVER}/observer-policy.json": (policy_file, 0o600),
        f"{OBSERVER}/server_observer_install.py": (helper, 0o600),
    }


class Runtime:
    def __init__(self, root):
        self.root = root
        for directory in FILES:
            check_private(root / directory)
        path = root / PANEL / "server_install.py"
        pinned_file(path, PANEL_HELPER)
        self.panel = runpy.run_path(str(path))
        self.docker = self.panel["Docker"]()
        pinned_file(root / OBSERVER / "observer_checks.py", OBSERVER_CHECKS)

    def observer(self):
        return runpy.run_path(str(self.root / OBSERVER / "server_observer_install.py"))

    def preflight(self, candidate):
        self.panel["validate_images"](candidate)
        require(candidate["commit"] != PREVIOUS["commit"]
                and all(candidate[key] != PREVIOUS[key] for key in ("application", "keycloak")),
                "CANDIDATE_MUST_BE_A_NEW_PAIRED_RELEASE")
        self.panel["require_marker"](PREVIOUS)
        require(json.loads(read_file(self.root / PANEL / "compose.json"))
                == self.panel["compose_document"](PREVIOUS), "PANEL_COMPOSE_CHANGED")
        pinned_file(self.root / OBSERVER / "observer-policy.json", OBSERVER_POLICY)
        pinned_file(self.root / OBSERVER / "server_observer_install.py", OBSERVER_HELPER)
        observer = self.observer()
        policy = observer["load_policy"]()
        observer["require_marker"](policy)
        containers = self.docker.containers()
        self.panel["validate_ownership"](containers)
        self.panel["verify_loopback_publications"](containers)
        observer["validate_containers"](containers, PREVIOUS["application"])
        scoped = [container for container in containers if self.panel["project_owned"](container)]
        require(len(scoped) == 4 and all(c["State"]["Status"] == "running" for c in scoped)
                and {self.service(c) for c in scoped} == {"nexus-db", "keycloak-db", "keycloak", "panel"},
                "PANEL_NOT_RUNNING")
        observers = [container for container in containers if observer["owned"](container)]
        require(len(observers) == 1 and observers[0]["State"]["Status"] == "running",
                "OBSERVER_NOT_RUNNING")
        self.verify_running_images(containers, PREVIOUS)
        return stage_update(read_state(self.root), candidate, self.panel, observer)

    @staticmethod
    def service(container):
        return (container["Config"].get("Labels") or {}).get("com.docker.compose.service")

    def verify_running_images(self, containers, images):
        expected = {"panel": images["application"], "keycloak": images["keycloak"]}
        actual = {self.service(c): c["Config"]["Image"] for c in containers
                  if self.panel["project_owned"](c) and self.service(c) in expected
                  and c["State"]["Status"] == "running"}
        require(actual == expected, "RUNNING_PANEL_IMAGE_CHANGED")

    def protected_containers(self):
        containers = self.docker.containers()
        self.panel["validate_ownership"](containers)
        return {
            c["Id"]: (c["Image"], c["State"]["Status"], c["State"].get("StartedAt"))
            for c in containers
            if (c["Config"].get("Labels") or {}).get("com.docker.compose.project")
            != "nexus-v2-phase11-vst-observer"
            and (not self.panel["project_owned"](c) or self.service(c) in {"nexus-db", "keycloak-db"})
        }

    def pull(self, candidate):
        for service in ("application", "keycloak"):
            reference = candidate[service]
            self.docker.call(["pull", reference], timeout=600)
            image, = json.loads(self.docker.call(["image", "inspect", reference]))
            labels = image["Config"]["Labels"] or {}
            require(image["Os"] == "linux" and image["Architecture"] == "amd64"
                    and labels.get("org.opencontainers.image.revision") == candidate["commit"]
                    and labels.get("org.opencontainers.image.source")
                    == "https://github.com/gon4arenkoe-eng/nexus-v2",
                    "PULLED_REVISION_CHANGED")
            if service == "keycloak":
                require(labels.get("org.opencontainers.image.version") == "keycloak-26.0.7-postgres"
                        and "KC_DB=postgres" in image["Config"]["Env"],
                        "KEYCLOAK_VERSION_CHANGED")

    def remove_observer(self, candidate):
        project = "nexus-v2-phase11-vst-observer"
        containers = self.docker.containers()
        self.panel["validate_ownership"](containers)
        app_images = {PREVIOUS["application"], candidate["application"]}
        provider_images = {PREVIOUS["keycloak"], candidate["keycloak"]}
        for container in containers:
            if self.panel["project_owned"](container):
                service = self.service(container)
                expected = {"panel": app_images, "keycloak": provider_images}.get(service)
                if expected is not None:
                    require(container["Config"]["Image"] in expected, "UNEXPECTED_PANEL_IMAGE")
        observer_ids = []
        for container in containers:
            labels = container["Config"].get("Labels") or {}
            if labels.get("com.docker.compose.project") != project:
                require(container.get("Name", "").strip("/") != project + "-observer-1",
                        "FOREIGN_OBSERVER_CONTAINER_NAME")
                continue
            require(labels.get("com.docker.compose.service") == "observer"
                    and labels.get("com.docker.compose.project.working_dir") == str(self.root / OBSERVER)
                    and container["Config"]["Image"] in app_images,
                    "OBSERVER_CONTAINER_OWNERSHIP")
            observer_ids.append(container["Id"])
        require(len(observer_ids) <= 1, "MULTIPLE_OBSERVER_CONTAINERS")
        if observer_ids:
            self.docker.call(["stop", *observer_ids], timeout=90)
            self.docker.call(["rm", *observer_ids], timeout=90)

    def start_panel(self):
        self.docker.compose([*UP, "keycloak", "panel"], timeout=150)

    def verify_panel(self, images):
        self.panel["wait_http"]("http://127.0.0.1:18090/realms/nexus-local/.well-known/openid-configuration")
        self.panel["wait_http"]("http://127.0.0.1:18082/")
        containers = self.docker.containers()
        self.panel["verify_loopback_publications"](containers)
        self.verify_running_images(containers, images)
        values = self.panel["read_secrets"]()
        for driver in ("scripts.phase11_f04_oidc_e2e", "scripts.phase11_provider_logout_replay"):
            self.panel["run_driver"](self.docker, driver, values)

    def verify_observer(self, *, resume_first=False):
        observer = self.observer()
        docker = observer["Docker"]()
        if resume_first:
            docker.compose([*UP, "observer"], timeout=120)
        observer["install"](docker, observer["load_policy"]())

    def record_panel(self, candidate):
        containers = self.docker.containers()
        database, = [c for c in containers if self.panel["project_owned"](c)
                     and self.service(c) == "nexus-db"]
        query = self.docker.call([
            "exec", "-i", database["Id"], "psql", "-X", "-A", "-t", "-w",
            "-v", "ON_ERROR_STOP=1", "-U", "nexus_f04", "-d", "nexus_f04",
        ], input="BEGIN READ ONLY;\nSELECT version_num FROM alembic_version;\n"
                 "SELECT (SELECT count(*) FROM execution_orders)::text || '|' || "
                 "(SELECT count(*) FROM execution_fills)::text;\nROLLBACK;\n")
        require("f5a7c9e1b304" in query.splitlines() and "0|0" in query.splitlines(),
                "PANEL_SCHEMA_OR_TRADING_ROWS_CHANGED")
        evidence = {
            "status": "PASS", "observed_at": datetime.now(UTC).isoformat(),
            "images": candidate, "project": self.panel["PROJECT"], "schema": "f5a7c9e1b304",
            "loopback_port_bindings_verified": True, "real_keycloak_acceptance": True,
            "unrelated_containers_unchanged": True, "execution_orders": 0, "execution_fills": 0,
            "exchange_credentials_configured": False, "trading_workers_started": False,
            "coordinated_r5_upgrade": True,
        }
        atomic_write(self.root / PANEL / "verification.json", encoded(evidence), 0o600)


def rollback(runtime, backup):
    old, candidate = read_backup(runtime.root, backup)
    runtime.panel["validate_images"](candidate)
    protected = runtime.protected_containers()
    runtime.remove_observer(candidate)
    write_state(runtime.root, old)
    runtime.start_panel()
    runtime.verify_observer(resume_first=True)
    runtime.verify_panel(PREVIOUS)
    require(runtime.protected_containers() == protected, "PROTECTED_CONTAINERS_CHANGED")
    update_journal(backup, "ROLLED_BACK")
    print("PHASE11_R5_ROLLBACK=PASS", flush=True)


def apply_upgrade(runtime, candidate):
    staged = runtime.preflight(candidate)
    runtime.pull(candidate)
    require(runtime.preflight(candidate) == staged, "INSTALLATION_CHANGED_DURING_PREFLIGHT")
    protected = runtime.protected_containers()
    old = read_state(runtime.root)
    backup = save_backup(runtime.root, old, candidate)
    print("PHASE11_R5_UPGRADE_BACKUP=" + str(backup), flush=True)
    try:
        runtime.remove_observer(candidate)
        write_state(runtime.root, staged)
        runtime.start_panel()
        runtime.verify_panel(candidate)
        runtime.verify_observer()
        require(runtime.protected_containers() == protected, "PROTECTED_CONTAINERS_CHANGED")
        runtime.record_panel(candidate)
        update_journal(backup, "UPGRADED")
    except (Exception, KeyboardInterrupt):
        try:
            rollback(runtime, backup)
        except (Exception, KeyboardInterrupt):
            print("PHASE11_R5_ROLLBACK=FAILED", flush=True)
            raise
        raise
    print("PHASE11_R5_UPGRADE=PASS", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--check", type=Path, metavar="VERIFIED_IMAGES_JSON")
    action.add_argument("--apply", type=Path, metavar="VERIFIED_IMAGES_JSON")
    action.add_argument("--rollback", type=Path, metavar="BACKUP_DIRECTORY")
    args = parser.parse_args()
    require(socket.gethostname().split(".", 1)[0] == "nexus-bot"
            and Path.home() == HOME and os.getuid() != 0, "UNEXPECTED_RUNTIME_HOST_OR_ACCOUNT")
    runtime = Runtime(HOME)
    if args.check:
        runtime.preflight(json.loads(read_file(args.check)))
        print("PHASE11_R5_UPGRADE_PREFLIGHT=PASS")
        return
    # The persistent r5 lock belongs to both observer operations and the paired upgrade.
    import fcntl

    lock = HOME / ".nexus-vst-observer.lock"
    with os.fdopen(os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600), "r+b") as stream:
        info = os.fstat(stream.fileno())
        require(info.st_uid == os.getuid() and info.st_mode & 0o077 == 0, "OBSERVER_LOCK_PERMISSIONS")
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.rollback:
            rollback(runtime, args.rollback)
        else:
            apply_upgrade(runtime, json.loads(read_file(args.apply)))


if __name__ == "__main__":
    try:
        main()
    except (Exception, KeyboardInterrupt) as error:
        print("PHASE11_R5_UPGRADE_FAILED=" + type(error).__name__, flush=True)
        if isinstance(error, RuntimeError) and re.fullmatch(r"[A-Z0-9_]{1,90}", str(error)):
            print("ERROR_CODE=" + str(error), flush=True)
        raise SystemExit(1) from None
