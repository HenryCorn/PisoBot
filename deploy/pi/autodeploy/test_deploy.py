import contextlib
import dataclasses
import io
import json
import os
import pathlib
import pwd
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import ci_gate
import deploy


def git(path, *args):
    return subprocess.check_output(
        ["git", "-C", str(path), *args], text=True, stderr=subprocess.DEVNULL,
        env=os.environ | {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"},
    ).strip()


class FakeController(deploy.Controller):
    def __init__(self, config):
        super().__init__(config)
        self.active = True
        self.failure = None
        self.backups = 0
        self.tests = []
        self.alerts = []
        self.healths = 0

    def properties(self, service=None):
        if service:
            return {"LoadState": "not-found"}
        return {"ActiveState": "active" if self.active else "inactive",
                "MainPID": "123" if self.active else "0", "NRestarts": "0",
                "InvocationID": "abc", "UnitFileState": "enabled", "User": "daemon"}

    def preflight(self):
        if not self.active:
            raise deploy.DeployError("Watcher not active")

    def command(self, args, **kwargs):
        if str(args[0]) == "/fake/backup":
            self.assert_stopped()
            if (kwargs["env"]["AUTODEPLOY_STATE_DIR"] != self.c.state_dir
                    or kwargs["env"]["AUTODEPLOY_ENV_FILE"] != self.c.env_file):
                raise AssertionError("Backup must receive the configured state and env paths")
            self.backups += 1
            if self.failure == "backup":
                raise deploy.DeployError("backup failed")
            return ""
        return super().command(args, **kwargs)

    def assert_stopped(self):
        if self.active:
            raise AssertionError("Backup attempted on a live watcher")

    def stop(self):
        if self.failure == "stop":
            raise deploy.DeployError("stop failed")
        self.active = False

    def start_health(self):
        self.healths += 1
        self.active = True
        if self.failure == "rollback-health" or (
                self.failure == "health" and self.selected()[0].name == self.head()):
            raise deploy.DeployError("health failed")

    def sandbox(self, command, source, venv, sha, network=False):
        self.tests.append((network, str(venv)))
        if network:
            (venv / "bin").mkdir(exist_ok=True)
            (venv / "bin/python").symlink_to(sys.executable) if not (venv / "bin/python").exists() else None
        elif self.failure == "test":
            raise deploy.DeployError("test failed")

    def send_alert(self, message):
        self.alerts.append(message)
        data = deploy.read_json(self.status)
        data.pop("pending_alert", None)
        deploy.save_json(self.status, data)


class TransactionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = pathlib.Path(self.temp.name)
        self.source = self.base / "source"
        self.source.mkdir()
        git(self.source, "init", "-b", "main")
        git(self.source, "config", "user.email", "test@example.invalid")
        git(self.source, "config", "user.name", "Test")
        (self.source / "requirements.txt").write_text("# baseline\n")
        (self.source / "app.py").write_text("old\n")
        git(self.source, "add", ".")
        git(self.source, "commit", "-m", "baseline")
        self.old = git(self.source, "rev-parse", "HEAD")
        self.root = self.base / "app"
        self.root.mkdir()
        (self.root / "venv/bin").mkdir(parents=True)
        (self.root / "venv/bin/python").symlink_to(sys.executable)
        self.config = deploy.Config(
            name="testapp", repository="example/app", repo_url=str(self.source),
            service="example.service", root=str(self.root), state_dir=str(self.base / "state"),
            env_file=str(self.base / "env"), build_user=pwd.getpwuid(os.getuid()).pw_name,
            test_command=["{python}", "-m", "unittest"], backup_hook=["/fake/backup"],
            min_free_bytes=0,
        )
        self.secure = mock.patch.object(deploy, "secure")
        self.secure.start()
        self.addCleanup(self.secure.stop)
        self.ci = mock.patch.object(ci_gate, "passed", return_value=True)
        self.ci.start()
        self.addCleanup(self.ci.stop)
        self.controller = FakeController(self.config)
        self.controller.initialize()
        self.controller.migrate(self.source, self.root / "venv", self.old)
        self.new = self.commit()

    def commit(self, requirements=None):
        with (self.source / "app.py").open("a") as handle:
            handle.write("change\n")
        if requirements is not None:
            (self.source / "requirements.txt").write_text(requirements)
        git(self.source, "add", ".")
        git(self.source, "commit", "-m", "candidate")
        return git(self.source, "rev-parse", "HEAD")

    def test_success_reuses_venv_and_backs_up_only_when_stopped(self):
        self.controller.run()
        self.assertEqual(self.controller.selected()[0].name, self.new)
        self.assertEqual(self.controller.selected()[1], self.root / "venv")
        self.assertEqual(self.controller.backups, 1)
        self.assertTrue(self.controller.active)
        self.assertFalse(self.controller.journal.exists())
        self.assertFalse(any(network for network, _ in self.controller.tests))
        self.assertTrue(self.controller.alerts)

    def test_changed_requirements_get_permanent_separate_venv(self):
        changed = self.commit("# changed\n")
        self.controller.run()
        self.assertEqual(self.controller.selected()[1], self.controller.venvs / changed)
        self.assertTrue((self.root / "venv/bin/python").exists())
        self.assertEqual(sum(network for network, _ in self.controller.tests), 1)

    def test_pending_ci_does_not_stop_or_prepare(self):
        with mock.patch.object(ci_gate, "passed", return_value=False):
            self.controller.run()
        self.assertEqual(self.controller.selected()[0].name, self.old)
        self.assertEqual(self.controller.backups, 0)

    def test_rate_limit_waits_without_marking_failed(self):
        with mock.patch.object(ci_gate, "passed", side_effect=ci_gate.GateError("limited", 1800)):
            self.controller.run()
        state = deploy.read_json(self.controller.status)
        self.assertIn("wait_until", state)
        self.assertNotIn("failed_sha", state)

    def test_test_failure_keeps_old_service_and_suppresses_sha(self):
        self.controller.failure = "test"
        with self.assertRaises(deploy.DeployError):
            self.controller.run()
        self.assertEqual(self.controller.selected()[0].name, self.old)
        self.assertTrue(self.controller.active)
        self.assertEqual(deploy.read_json(self.controller.status)["failed_sha"], self.new)
        self.controller.failure = None
        self.controller.run()
        self.assertEqual(self.controller.backups, 0)

    def test_backup_failure_rolls_back_without_switching(self):
        self.controller.failure = "backup"
        with self.assertRaises(deploy.DeployError):
            self.controller.run()
        self.assertEqual(self.controller.selected()[0].name, self.old)
        self.assertTrue(self.controller.active)
        self.assertFalse(self.controller.journal.exists())

    def test_health_failure_restores_both_pointers(self):
        self.new = self.commit("# new environment\n")
        self.controller.failure = "health"
        with self.assertRaises(deploy.DeployError):
            self.controller.run()
        self.assertEqual(self.controller.selected(), (self.controller.releases / self.old, self.root / "venv"))
        self.assertTrue(self.controller.active)
        self.assertEqual(deploy.read_json(self.controller.status)["failed_sha"], self.new)

    def test_rollback_failure_leaves_stopped_with_journal(self):
        self.controller.failure = "rollback-health"
        with self.assertRaises(deploy.DeployError):
            self.controller.run()
        self.assertFalse(self.controller.active)
        self.assertTrue(self.controller.journal.exists())

    def test_stop_failure_never_switches(self):
        self.controller.failure = "stop"
        with self.assertRaises(deploy.DeployError):
            self.controller.run()
        self.assertEqual(self.controller.selected()[0].name, self.old)
        self.assertEqual(self.controller.backups, 0)
        self.assertTrue(self.controller.journal.exists())

    def test_new_head_supersedes_staging(self):
        original_prepare = self.controller.prepare
        def prepare(*args):
            result = original_prepare(*args)
            self.commit()
            return result
        with mock.patch.object(self.controller, "prepare", side_effect=prepare):
            self.controller.run()
        self.assertEqual(self.controller.selected()[0].name, self.old)
        self.assertEqual(self.controller.backups, 0)

    def test_interruption_at_every_checkpoint_reverts_on_boot(self):
        self.new = self.commit("# interrupted dependency change\n")
        for phase in ("prepared", "stopped", "switching", "selected", "rolling-back"):
            with self.subTest(phase=phase):
                previous, venv = self.controller.selected()
                target, candidate_venv = self.controller.prepare(self.new, previous, venv)
                original_checkpoint = self.controller.checkpoint
                def interrupt(data, current_phase):
                    original_checkpoint(data, current_phase)
                    if current_phase == phase:
                        raise SystemExit("simulated power loss")
                self.controller.failure = "health" if phase == "rolling-back" else None
                with mock.patch.object(self.controller, "checkpoint", side_effect=interrupt):
                    with self.assertRaises(SystemExit):
                        self.controller.transaction(target, candidate_venv)
                self.controller.active = False
                self.controller.failure = None
                self.controller.recover(boot=True)
                self.assertEqual(self.controller.selected()[0].name, self.old)
                self.assertFalse(self.controller.journal.exists())
                self.assertFalse(self.controller.active)

    def test_partial_pointer_switch_recovery(self):
        self.new = self.commit("# partial switch dependency change\n")
        old, venv = self.controller.selected()
        target, candidate_venv = self.controller.prepare(self.new, old, venv)
        self.controller.checkpoint(
            {"previous": self.old, "previous_venv": str(venv), "candidate": self.new, "phase": "switching"},
            "switching")
        deploy.switch(self.controller.current, target)
        self.controller.active = False
        self.controller.recover(boot=True)
        self.assertEqual(self.controller.selected(), (old, venv))

    def test_dirty_release_refuses_deployment(self):
        (self.controller.releases / self.old / "app.py").write_text("dirty\n")
        with self.assertRaises(deploy.DeployError):
            self.controller.run()
        self.assertTrue(self.controller.active)

    def test_rewind_refused(self):
        self.controller.run()
        with mock.patch.object(self.controller, "head", return_value=self.old):
            with self.assertRaises(deploy.DeployError):
                self.controller.run()
        self.assertEqual(self.controller.selected()[0].name, self.new)

    def test_retention_keeps_three_and_shared_venv(self):
        self.controller.run()
        for _ in range(3):
            self.commit()
            self.controller.run()
        self.assertEqual(len(list(self.controller.releases.iterdir())), 3)
        self.assertTrue((self.root / "venv/bin/python").exists())

    def test_retention_prefers_successful_releases_over_failed_staging(self):
        self.controller.run()
        second = self.commit()
        self.controller.failure = "health"
        with self.assertRaises(deploy.DeployError):
            self.controller.run()
        self.controller.failure = None
        self.commit()
        self.controller.run()
        self.assertTrue((self.controller.releases / self.old).exists())
        self.assertFalse((self.controller.releases / second).exists())


class HealthAndSafetyTests(unittest.TestCase):
    def controller(self):
        return deploy.Controller(deploy.Config(
            name="example", repository="example/app", repo_url="https://github.com/example/app.git",
            service="example.service", root="/opt/example", state_dir="/var/lib/example",
            env_file="/etc/example/env", build_user="nobody", test_command=["{python}"],
            backup_hook=["/opt/hooks/backup.sh"], health_message="fresh", health_timeout=4,
        ))

    def test_health_uses_invocation_and_pid_and_rejects_restarts(self):
        controller = self.controller()
        props = {"ActiveState": "active", "MainPID": "42", "InvocationID": "unique", "NRestarts": "0"}
        with mock.patch.object(controller, "properties", side_effect=[props, dict(props, NRestarts="1")]), \
                mock.patch.object(controller, "command"):
            with self.assertRaises(deploy.DeployError):
                controller.start_health()

    def test_health_requires_fresh_journal_message(self):
        controller = self.controller()
        props = {"ActiveState": "active", "MainPID": "42", "InvocationID": "unique", "NRestarts": "0"}
        ticks = iter((0, 0, 1, 2, 3, 4, 5))
        with mock.patch.object(controller, "properties", return_value=props), \
                mock.patch.object(controller, "command", return_value="") as command, \
                mock.patch.object(deploy.time, "monotonic", side_effect=lambda: next(ticks)), \
                mock.patch.object(deploy.time, "sleep"):
            with self.assertRaises(deploy.DeployError):
                controller.start_health()
        journal = command.call_args_list[1].args[0]
        self.assertIn("_PID=42", journal)
        self.assertIn("_SYSTEMD_INVOCATION_ID=unique", journal)

    def test_fresh_message_requires_stability_and_listener_failure_rejects(self):
        controller = self.controller()
        props = {"ActiveState": "active", "MainPID": "42", "InvocationID": "unique", "NRestarts": "0"}
        with mock.patch.object(controller, "properties", return_value=props), \
                mock.patch.object(controller, "command", return_value='{"MESSAGE":"fresh"}'), \
                mock.patch.object(deploy.time, "monotonic", side_effect=[0, 1, 1, 1, 2, 3]), \
                mock.patch.object(deploy.time, "sleep"):
            controller.start_health()
        with mock.patch.object(controller, "properties", return_value=props), \
                mock.patch.object(controller, "command", return_value='{"MESSAGE":"listener failed"}'):
            with self.assertRaises(deploy.DeployError):
                controller.start_health()

    def test_alert_errors_never_print_token_url(self):
        controller = self.controller()
        with tempfile.TemporaryDirectory() as directory:
            controller.status = pathlib.Path(directory) / "status"
            env = pathlib.Path(directory) / "env"
            env.write_text("TELEGRAM_BOT_TOKEN=private-token\nTELEGRAM_CHAT_ID=1\n")
            env.chmod(0o600)
            controller.c.env_file = str(env)
            with mock.patch.object(deploy, "secure"), \
                    mock.patch.object(deploy.urllib.request, "urlopen",
                                      side_effect=OSError("https://private-token")), \
                    contextlib.redirect_stdout(io.StringIO()) as output:
                controller.alert("deploy failed")
            self.assertNotIn("private-token", output.getvalue())
            self.assertIn("pending_alert", json.loads(controller.status.read_text()))
            with mock.patch.object(deploy, "secure"), \
                    mock.patch.object(deploy.urllib.request, "urlopen",
                                      return_value=io.BytesIO(b'{"ok":true}')):
                controller.send_alert("deploy failed")
            self.assertNotIn("pending_alert", json.loads(controller.status.read_text()))

    def test_service_writable_controller_path_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "config"
            path.write_text("{}")
            path.chmod(0o666)
            with self.assertRaises(deploy.DeployError):
                deploy.secure(path)

    def test_queued_alert_fails_polling_but_does_not_block_boot_recovery(self):
        config = self.controller().c
        controller = mock.MagicMock()
        controller.lock.return_value = contextlib.nullcontext()
        with mock.patch.object(deploy, "Controller", return_value=controller), \
                mock.patch.object(deploy.Config, "load", return_value=config), \
                mock.patch.object(deploy.os, "geteuid", return_value=0), \
                mock.patch.object(deploy.os, "umask"), \
                mock.patch.object(deploy.sys, "platform", "linux"), \
                mock.patch.object(deploy, "read_json", return_value={"pending_alert": "queued"}):
            self.assertEqual(deploy.main(["--config", "/fake/config", "run"]), 1)
            self.assertEqual(deploy.main(["--config", "/fake/config", "recover", "--boot"]), 0)


if __name__ == "__main__":
    unittest.main()
