"""Rehearse Phase 11 version transitions against isolated POSIX files."""

from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch

from scripts import phase11_r5_upgrade as upgrade


CANDIDATE = {
    "commit": "a" * 40,
    "application": "ghcr.io/gon4arenkoe-eng/nexus-v2@sha256:" + "b" * 64,
    "keycloak": "ghcr.io/gon4arenkoe-eng/nexus-v2@sha256:" + "c" * 64,
}
POLICY = {
    "application_image": upgrade.PREVIOUS["application"], "commit": upgrade.PREVIOUS["commit"],
    "workspace": "test-workspace", "risk_limits": {"max_leverage": "5"},
}
POLICY_FILE = upgrade.encoded(POLICY)
POLICY_PIN = upgrade.sha(POLICY_FILE)
HELPER = f'POLICY_SHA256 = "{POLICY_PIN}"\n'.encode("ascii")
PANEL = upgrade.PANEL
OBSERVER = upgrade.OBSERVER


def panel_compose(images):
    return {"images": images}


def observer_compose(image):
    return {"image": image}


def old_files():
    env = (
        b"BINGX_VST_API_KEY=synthetic-test-key\nBINGX_VST_SECRET_KEY=synthetic-test-secret\n"
        b"NEXUS_OBSERVER_POLICY_JSON=" + json.dumps(POLICY, separators=(",", ":")).encode() + b"\n"
        b"NEXUS_RUNTIME_PORT=18083\n"
    )
    return {
        f"{PANEL}/owner.json": (upgrade.encoded({"images": upgrade.PREVIOUS}), 0o644),
        f"{PANEL}/compose.json": (upgrade.encoded(panel_compose(upgrade.PREVIOUS)), 0o644),
        f"{PANEL}/verification.json": (upgrade.encoded({"status": "PASS"}), 0o644),
        f"{OBSERVER}/owner.json": (upgrade.encoded({
            "image": upgrade.PREVIOUS["application"], "project": "observer",
            "policy_sha256": POLICY_PIN, "environment_sha256": upgrade.sha(env),
        }), 0o600),
        f"{OBSERVER}/compose.json": (upgrade.encoded(observer_compose(upgrade.PREVIOUS["application"])), 0o600),
        f"{OBSERVER}/observer.env": (env, 0o600),
        f"{OBSERVER}/observer-policy.json": (POLICY_FILE, 0o600),
        f"{OBSERVER}/server_observer_install.py": (HELPER, 0o600),
        f"{OBSERVER}/verification.json": (upgrade.encoded({"status": "PASS"}), 0o600),
    }


def stage(state):
    return upgrade.stage_update(
        state, CANDIDATE, {"compose_document": panel_compose}, {"compose_document": observer_compose}
    )


class StageTests(TestCase):
    def test_policy_change_preserves_saved_credentials_and_risk_limits(self):
        original = old_files()
        with patch.object(upgrade, "OBSERVER_POLICY", POLICY_PIN):
            staged = stage(original)
        new_policy = json.loads(staged[f"{OBSERVER}/observer-policy.json"][0])
        self.assertEqual(new_policy, dict(POLICY, application_image=CANDIDATE["application"],
                                          commit=CANDIDATE["commit"]))
        previous_env = original[f"{OBSERVER}/observer.env"][0]
        staged_env = staged[f"{OBSERVER}/observer.env"][0]
        untouched = lambda value: [
            line for line in value.splitlines() if not line.startswith(b"NEXUS_OBSERVER_POLICY_JSON=")
        ]
        self.assertEqual(untouched(previous_env), untouched(staged_env))
        observer_owner = json.loads(staged[f"{OBSERVER}/owner.json"][0])
        self.assertEqual(observer_owner["environment_sha256"], upgrade.sha(staged_env))
        self.assertIn(observer_owner["policy_sha256"].encode(),
                      staged[f"{OBSERVER}/server_observer_install.py"][0])
        self.assertEqual(json.loads(staged[f"{PANEL}/owner.json"][0])["images"], CANDIDATE)
        self.assertEqual(len(staged), 7)

    def test_mismatched_observer_policy_is_rejected(self):
        original = old_files()
        key = f"{OBSERVER}/observer.env"
        original[key] = (original[key][0].replace(b"NEXUS_OBSERVER_POLICY_JSON=", b"UNEXPECTED="), 0o600)
        with patch.object(upgrade, "OBSERVER_POLICY", POLICY_PIN):
            with self.assertRaisesRegex(RuntimeError, "OBSERVER_POLICY_ENVIRONMENT_MISMATCH"):
                stage(original)


class SimulatedRuntime:
    def __init__(self, root, failure=None):
        self.root = root
        self.panel = {"validate_images": self.validate_images}
        self.panel_image = upgrade.PREVIOUS["application"]
        self.observer_image = upgrade.PREVIOUS["application"]
        self.failure = failure
        self.calls = []

    def fail_once(self, stage):
        if self.failure == stage:
            self.failure = None
            raise RuntimeError("INJECTED_" + stage.upper())

    @staticmethod
    def validate_images(images):
        assert images == CANDIDATE

    def preflight(self, candidate):
        self.validate_images(candidate)
        return stage(upgrade.read_state(self.root))

    def pull(self, _candidate):
        self.calls.append("pull")
        self.fail_once("pull")

    def protected_containers(self):
        return {"postgres": "original", "fvg": "original", "keycloak-postgres": "original"}

    def remove_observer(self, _candidate):
        self.calls.append("remove-observer")
        self.observer_image = None

    def start_panel(self):
        self.calls.append("start-panel")
        marker = json.loads((self.root / PANEL / "owner.json").read_text())
        self.panel_image = marker["images"]["application"]
        self.fail_once("panel_start")

    def verify_panel(self, candidate):
        self.calls.append("verify-panel")
        assert self.panel_image == candidate["application"]
        self.fail_once("provider_acceptance")

    def verify_observer(self, *, resume_first=False):
        self.calls.append("resume-observer" if resume_first else "verify-observer")
        marker = json.loads((self.root / OBSERVER / "owner.json").read_text())
        self.observer_image = marker["image"]
        assert self.panel_image == self.observer_image
        self.fail_once("observer_acceptance")

    def record_panel(self, _candidate):
        self.calls.append("record-panel")
        self.fail_once("database_guard")


@skipUnless(os.name == "posix", "private file modes require a POSIX filesystem")
class TransactionTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.initial = old_files()
        for directory in (PANEL, OBSERVER):
            (self.root / directory).mkdir(mode=0o700)
        upgrade.write_state(self.root, self.initial)
        pins = patch.multiple(upgrade, OBSERVER_POLICY=POLICY_PIN, OBSERVER_HELPER=upgrade.sha(HELPER))
        pins.start()
        self.addCleanup(pins.stop)
        self.output = StringIO()
        capture = redirect_stdout(self.output)
        capture.__enter__()
        self.addCleanup(capture.__exit__, None, None, None)

    def backup(self):
        backup, = self.root.glob(upgrade.BACKUP_PREFIX + "*")
        self.assertEqual(upgrade.file_mode(backup), 0o700)
        return backup

    def assert_restored(self, runtime):
        self.assertEqual(upgrade.read_state(self.root), self.initial)
        self.assertEqual(runtime.panel_image, upgrade.PREVIOUS["application"])
        self.assertEqual(runtime.observer_image, upgrade.PREVIOUS["application"])
        self.assertEqual(json.loads((self.backup() / "journal.json").read_text())["status"], "ROLLED_BACK")
        self.assertNotIn("synthetic-test", self.output.getvalue())

    def test_successful_upgrade_and_manual_rollback(self):
        runtime = SimulatedRuntime(self.root)
        upgrade.apply_upgrade(runtime, CANDIDATE)
        self.assertEqual(runtime.panel_image, CANDIDATE["application"])
        self.assertEqual(runtime.observer_image, CANDIDATE["application"])
        journal = json.loads((self.backup() / "journal.json").read_text())
        self.assertEqual(journal["status"], "UPGRADED")
        self.assertEqual(upgrade.file_mode(self.backup() / OBSERVER / "observer.env"), 0o600)
        upgrade.rollback(runtime, self.backup())
        self.assert_restored(runtime)

    def test_partial_config_write_restores_all_original_files(self):
        runtime = SimulatedRuntime(self.root)
        write = upgrade.write_state

        def interrupt_staging(root, state):
            if len(state) == 7:
                name = f"{PANEL}/owner.json"
                write(root, {name: state[name]})
                raise RuntimeError("INJECTED_CONFIG_WRITE")
            write(root, state)

        with patch.object(upgrade, "write_state", interrupt_staging):
            with self.assertRaisesRegex(RuntimeError, "INJECTED_CONFIG_WRITE"):
                upgrade.apply_upgrade(runtime, CANDIDATE)
        self.assert_restored(runtime)

    def test_load_failure_leaves_live_config_and_services_untouched(self):
        runtime = SimulatedRuntime(self.root, "pull")
        with self.assertRaisesRegex(RuntimeError, "INJECTED_PULL"):
            upgrade.apply_upgrade(runtime, CANDIDATE)
        self.assertEqual(upgrade.read_state(self.root), self.initial)
        self.assertEqual(runtime.calls, ["pull"])
        self.assertFalse(list(self.root.glob(upgrade.BACKUP_PREFIX + "*")))

    def test_changed_backup_is_rejected_before_stopping_services(self):
        runtime = SimulatedRuntime(self.root)
        upgrade.apply_upgrade(runtime, CANDIDATE)
        backup = self.backup()
        (backup / PANEL / "owner.json").write_text("changed")
        with self.assertRaisesRegex(RuntimeError, "BACKUP_FILE_CHANGED"):
            upgrade.rollback(runtime, backup)
        self.assertEqual(runtime.panel_image, CANDIDATE["application"])
        self.assertEqual(runtime.observer_image, CANDIDATE["application"])

    def assert_failure_rolls_back(self, stage):
        runtime = SimulatedRuntime(self.root, stage)
        with self.assertRaisesRegex(RuntimeError, "INJECTED_" + stage.upper()):
            upgrade.apply_upgrade(runtime, CANDIDATE)
        self.assert_restored(runtime)

    def test_failed_panel_start_rolls_back_both(self):
        self.assert_failure_rolls_back("panel_start")

    def test_failed_provider_acceptance_rolls_back_both(self):
        self.assert_failure_rolls_back("provider_acceptance")

    def test_failed_observer_acceptance_rolls_back_both(self):
        self.assert_failure_rolls_back("observer_acceptance")

    def test_failed_database_guard_rolls_back_both(self):
        self.assert_failure_rolls_back("database_guard")
