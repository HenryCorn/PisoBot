#!/usr/bin/env python3
"""Destructive ONLY to this script's new /opt/autodeploy-test fixture and fake units."""

import dataclasses
import io
import json
import os
import pathlib
import shutil
import subprocess
import sys
import unittest
from unittest import mock

import ci_gate
import deploy


ROOT = pathlib.Path("/opt/autodeploy-test")
WATCH = "autodeploy-fake-watch.service"
RECOVER = "autodeploy-fake-recover.service"
UNITS = [pathlib.Path("/etc/systemd/system") / name for name in (WATCH, RECOVER)]


def command(*args):
    return subprocess.check_output([str(arg) for arg in args], text=True,
                                   env=deploy.BASE_ENV, stderr=subprocess.STDOUT).strip()


class PiRehearsal(unittest.TestCase):
    def setUp(self):
        self.assertEqual(os.geteuid(), 0)
        self.assertFalse(ROOT.exists(), "Refuse to overwrite another pane's fixture")
        self.assertTrue(all(not path.exists() for path in UNITS), "Fake unit names already exist")
        os.umask(0o022)
        ROOT.mkdir(mode=0o755)
        (ROOT / ".owned-fixture").write_text("pisobot-autodeploy-rehearsal\n")
        self.addCleanup(self.cleanup_fixture)
        self.repo, self.app = ROOT / "repo", ROOT / "app"
        self.repo.mkdir()
        self.app.mkdir()
        (ROOT / "state").mkdir(mode=0o700)
        (ROOT / "state/sentinel").write_text("fake application state\n")
        (ROOT / "fake.env").write_text("# no real Telegram credentials in this fixture\n")
        (ROOT / "fake.env").chmod(0o600)
        command("git", "-C", self.repo, "init", "-b", "main")
        command("git", "-C", self.repo, "config", "user.name", "Fixture")
        command("git", "-C", self.repo, "config", "user.email", "fixture@example.invalid")
        (self.repo / ".gitignore").write_text("__pycache__/\n")
        (self.repo / "requirements.txt").write_text("# initial\n")
        (self.repo / "tests").mkdir()
        (self.repo / "tests/test_dummy.py").write_text(
            "import os, pathlib, unittest\n"
            "class Dummy(unittest.TestCase):\n"
            " def test_isolation(self):\n"
            "  self.assertNotEqual(os.geteuid(), 0)\n"
            "  self.assertNotIn('FAKE_LEAK', os.environ)\n"
            "  self.assertNotIn('TELEGRAM_BOT_TOKEN', os.environ)\n"
            "  self.assertTrue(os.environ['HOME'].startswith('/opt/autodeploy-test/app/scratch/'))\n"
            "  pathlib.Path(os.environ['STATE_DIR'], 'test-write').write_text('isolated')\n"
            "  with self.assertRaises(PermissionError):\n"
            "   pathlib.Path('/opt/autodeploy-test/state/sentinel').read_text()\n"
            "  with self.assertRaises(PermissionError):\n"
            "   pathlib.Path('/opt/autodeploy-test/fake.env').read_text()\n"
        )
        self.write_app()
        self.old = self.commit()
        command("/usr/bin/python3", "-m", "venv", "--without-pip", self.app / "venv")
        hook = ROOT / "backup.sh"
        hook.write_text(
            "#!/bin/bash\nset -euo pipefail\n"
            f"test \"$(systemctl show {WATCH} -p MainPID --value)\" = 0\n"
            f"test \"$(systemctl show {WATCH} -p ActiveState --value)\" = inactive\n"
            "cp /opt/autodeploy-test/state/sentinel /opt/autodeploy-test/fake-backup\n"
        )
        hook.chmod(0o755)
        self.config = deploy.Config(
            name="autodeploy-fake", repository="example/fixture", repo_url=str(self.repo),
            service=WATCH, root=str(self.app), state_dir=str(ROOT / "state"),
            env_file=str(ROOT / "fake.env"), build_user="nobody",
            test_command=["{python}", "-m", "unittest", "discover", "-s", "tests"],
            backup_hook=[str(hook)], maintenance_lock=str(ROOT / "maintenance.lock"),
            min_free_bytes=0, health_message="FAKE cycle complete",
            health_failure="listener failed", health_timeout=6, command_timeout=900,
        )
        self.config_path = ROOT / "app.conf"
        self.config_path.write_text(json.dumps(dataclasses.asdict(self.config)))
        self.config.validate()
        self.controller = deploy.Controller(deploy.Config.load(self.config_path))
        with self.controller.lock():
            self.controller.initialize()
            self.controller.migrate(self.repo, self.app / "venv", self.old)
        code = pathlib.Path(__file__).resolve().parent / "deploy.py"
        UNITS[1].write_text(
            "[Service]\nType=oneshot\nRemainAfterExit=yes\n"
            f"ExecStart=/usr/bin/python3 {code} --config {self.config_path} recover --boot\n"
        )
        UNITS[0].write_text(
            f"[Unit]\nRequires={RECOVER}\nAfter={RECOVER}\n"
            "[Service]\nType=simple\nUser=daemon\nGroup=daemon\n"
            f"WorkingDirectory={self.app}/current\n"
            f"ExecStart={self.app}/runtime-venv/bin/python app.py\n"
            "Environment=PYTHONDONTWRITEBYTECODE=1\nRestart=always\nRestartSec=1\n"
            "[Install]\nWantedBy=multi-user.target\n"
        )
        command("systemctl", "daemon-reload")
        command("systemctl", "enable", WATCH)
        self.controller.start_health()
        self.api = mock.patch.object(ci_gate, "api", side_effect=self.fake_api)
        self.api.start()
        self.addCleanup(self.api.stop)
        self.telegram = mock.patch.object(deploy.urllib.request, "urlopen",
                                          side_effect=lambda *args, **kwargs: io.BytesIO(b'{"ok":true}'))
        self.telegram.start()
        self.addCleanup(self.telegram.stop)

    def cleanup_fixture(self):
        if not ROOT.exists():
            return
        if (ROOT / ".owned-fixture").read_text() != "pisobot-autodeploy-rehearsal\n":
            raise RuntimeError("Refuse to remove an unknown fixture")
        errors = []
        for unit, args in ((UNITS[0], ("systemctl", "disable", "--now", WATCH)),
                           (UNITS[1], ("systemctl", "stop", RECOVER))):
            if not unit.exists():
                continue
            result = subprocess.run(args, capture_output=True, text=True)
            if result.returncode:
                errors.append(f"Cleanup command failed: {args}")
        if errors:
            raise RuntimeError("; ".join(errors))
        if (ROOT / "app.conf").exists():
            deploy.Controller(deploy.Config.load(ROOT / "app.conf")).finish_build()
        logs = ROOT / "app/deploy-logs"
        if not getattr(self, "_fixture_success", False) and logs.is_dir():
            for path in sorted(logs.glob("*.log")):
                print(f"FAKE LOG {path.name}\n{path.read_text()}", flush=True)
        for path in UNITS:
            path.unlink(missing_ok=True)
        command("systemctl", "daemon-reload")
        shutil.rmtree(ROOT)

    def write_app(self, message="FAKE cycle complete"):
        (self.repo / "app.py").write_text(
            f"import time\nprint({message!r}, flush=True)\nwhile True: time.sleep(60)\n")

    def commit(self):
        command("git", "-C", self.repo, "add", ".")
        command("git", "-C", self.repo, "commit", "-m", "fixture change")
        return command("git", "-C", self.repo, "rev-parse", "HEAD")

    def fake_api(self, path, query=None):
        if path.endswith("/runs"):
            head = command("git", "-C", self.repo, "rev-parse", "HEAD")
            return {"workflow_runs": [{
                "id": 1, "workflow_id": 2, "event": "push", "head_branch": "main",
                "head_sha": head, "head_repository": {"full_name": self.config.repository},
                "status": "completed", "conclusion": "success",
            }]}
        if path.endswith("/jobs"):
            return {"jobs": [{"name": "unittest", "status": "completed", "conclusion": "success"}]}
        return {"name": "Tests", "state": "active", "id": 2}

    def run_controller(self):
        with self.controller.lock():
            self.controller.initialize()
            self.controller.run()

    def test_complete_flow(self):
        os.environ["FAKE_LEAK"] = "must-not-reach-candidate"
        self.addCleanup(os.environ.pop, "FAKE_LEAK", None)
        self.write_app()
        (self.repo / "change.txt").write_text("candidate\n")
        first = self.commit()
        self.run_controller()
        self.assertEqual(self.controller.selected()[0].name, first)
        self.assertEqual(self.controller.selected()[1], self.app / "venv")
        self.assertTrue((ROOT / "fake-backup").exists())
        print("SCENARIO deploy + unprivileged isolation + unchanged requirements: PASS")

        (self.repo / "requirements.txt").write_text("# changed requirements, still no downloads\n")
        second = self.commit()
        self.run_controller()
        self.assertEqual(self.controller.selected()[1], self.app / "venvs" / second)
        for tree in (self.controller.selected()[0], self.controller.selected()[1]):
            self.assertEqual(tree.stat().st_uid, 0)
            self.assertEqual(tree.stat().st_mode & 0o777, 0o755)
        print("SCENARIO permanent new venv + root ownership/umask: PASS")

        self.write_app("no healthy cycle")
        bad = self.commit()
        with self.assertRaises(deploy.DeployError):
            self.run_controller()
        self.assertEqual(self.controller.selected()[0].name, second)
        self.assertEqual(deploy.read_json(self.controller.status)["failed_sha"], bad)
        self.run_controller()
        print("SCENARIO real journal health timeout + rollback + failed SHA suppression: PASS")

        self.write_app()
        good = self.commit()
        with self.controller.lock():
            target, venv = self.controller.prepare(good, *self.controller.selected())
            checkpoint = self.controller.checkpoint
            def interrupt(data, phase):
                checkpoint(data, phase)
                if phase == "selected":
                    raise SystemExit("simulated interruption")
            with mock.patch.object(self.controller, "checkpoint", side_effect=interrupt):
                with self.assertRaises(SystemExit):
                    self.controller.transaction(target, venv)
        self.assertEqual(self.controller.properties()["MainPID"], "0")
        command("systemctl", "restart", RECOVER)
        self.assertEqual(self.controller.selected()[0].name, second)
        self.assertFalse(self.controller.journal.exists())
        self.controller.start_health()
        print("SCENARIO actual required boot-recovery unit before watcher startup: PASS")

        with self.controller.lock():
            with self.assertRaises(BlockingIOError):
                with self.controller.lock():
                    self.fail("Concurrent maintenance lock was acquired")
        print("SCENARIO concurrent maintenance exclusion: PASS")

        for index in range(2):
            (self.repo / "change.txt").write_text(f"retention-{index}\n")
            self.commit()
            self.run_controller()
        self.assertEqual(len(list(self.controller.releases.iterdir())), 3)
        self.assertEqual((ROOT / "state/sentinel").read_text(), "fake application state\n")
        print("SCENARIO retention + application state preserved: PASS")
        self._fixture_success = True


if __name__ == "__main__":
    try:
        result = unittest.main(exit=False)
        sys.exit(0 if result.result.wasSuccessful() else 1)
    finally:
        if ROOT.exists() and (ROOT / ".owned-fixture").is_file():
            PiRehearsal("test_complete_flow").cleanup_fixture()
