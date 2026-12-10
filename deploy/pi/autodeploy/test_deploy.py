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
        self.phases = []
        self.commands = []
        self.restarted = []

    def properties(self, service=None):
        if service and "-build-" in service:
            return {"LoadState": "not-found"}
        if service:
            return {"LoadState": "loaded", "ActiveState": "active"}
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
        if list(map(str, args[:2])) == ["systemctl", "restart"]:
            if self.failure == "dependent":
                raise deploy.DeployError("restart failed")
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

    def python_version(self):
        return 3, 13, "aarch64"

    def sandbox(self, command, source, sha, phase, writable=None, network=False, inputs=None,
                writable_source=False):
        self.tests.append((network, str(writable or command[0])))
        self.phases.append((phase, writable, network, writable_source, inputs))
        self.commands.append((phase, list(command)))
        if writable is not None:
            (writable / "bin").mkdir(exist_ok=True)
            if not (writable / "bin/python").exists():
                (writable / "bin/python").symlink_to(sys.executable)
        elif self.failure == "test":
            raise deploy.DeployError("test failed")

    def restart_dependents(self, reason):
        self.restarted.append(reason)
        return super().restart_dependents(reason)

    def send_alert(self, message):
        self.alerts.append(message)
        data = deploy.read_json(self.status)
        data.pop("pending_alert", None)
        deploy.save_json(self.status, data)


class TransactionBase(unittest.TestCase):
    extra = {}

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
            min_free_bytes=0, **({"test_command": ["{python}", "-m", "unittest"],
                                  "backup_hook": ["/fake/backup"]} | self.extra),
        )
        self.secure = mock.patch.object(deploy, "secure")
        self.secure.start()
        self.addCleanup(self.secure.stop)
        self.ci = mock.patch.object(ci_gate, "passed", return_value=True)
        self.gate = self.ci.start()
        self.addCleanup(self.ci.stop)
        self.controller = FakeController(self.config)
        self.controller.initialize()
        self.adopt_baseline()
        self.new = self.commit()

    def adopt_baseline(self):
        """Fixture baseline with a pre-existing venv, so venv-reuse paths stay observable."""
        target = self.controller.releases / self.old
        self.controller.git("--git-dir", self.controller.cache, "fetch", "--no-tags", self.source, self.old)
        self.controller.git("--git-dir", self.controller.cache, "worktree", "add", "--detach", target, self.old)
        deploy.switch(self.controller.current, target)
        deploy.switch(self.controller.runtime_venv, self.root / "venv")
        now = deploy.time.time()
        deploy.save_json(self.controller.meta / f"{self.old}.json",
                         {"venv": str(self.root / "venv"), "staged_at": now, "deployed_at": now})

    def commit(self, requirements=None, **files):
        with (self.source / "app.py").open("a") as handle:
            handle.write("change\n")
        if requirements is not None:
            (self.source / "requirements.txt").write_text(requirements)
        for name, text in files.items():
            path = self.source / name.replace("_", ".")
            path.unlink() if text is None else path.write_text(text)
        git(self.source, "add", "-A")
        git(self.source, "commit", "-m", "candidate")
        return git(self.source, "rev-parse", "HEAD")


class TransactionTests(TransactionBase):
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


PYPROJECT = """[build-system]
requires = ["setuptools>=68"]
build-backend = "setuptools.build_meta"

[project]
name = "app"
version = "1"
dependencies = ["httpx==0.28.1", "pydantic>=2"]

[project.optional-dependencies]
test = ["pytest>=8"]
"""


class LayeredInstallTests(TransactionBase):
    extra = {"install_mode": "lock-or-pyproject", "app_install": True, "pyproject_extras": ["test"],
             "ci_gate": False, "backup_hook": None, "restart_after": ["dependent.service"]}

    def setUp(self):
        super().setUp()
        self.new = self.commit(pyproject_toml=PYPROJECT, requirements_lock="httpx==0.28.1\n")

    def deps(self):
        return sorted(path.name for path in self.controller.venvs.iterdir() if path.name.startswith("deps-"))

    def test_deps_venv_reused_until_inputs_change_and_app_gets_own_venv(self):
        self.controller.run()
        self.gate.assert_not_called()
        self.assertEqual(self.controller.backups, 0)
        selected = self.controller.selected()
        self.assertEqual(selected, (self.controller.releases / self.new, self.controller.venvs / self.new))
        meta = deploy.read_json(self.controller.meta / f"{self.new}.json")
        self.assertEqual(pathlib.Path(meta["deps_venv"]).name, self.deps()[0])
        phases = [(phase, network, source) for phase, _, network, source, _ in self.controller.phases]
        self.assertEqual(phases, [("deps", True, False), ("install", False, True), ("test", False, False)])
        inputs = self.controller.phases[0][4]
        self.assertEqual(inputs, {"build.txt": "setuptools>=68\n"})
        self.assertEqual(self.controller.restarted, [f"Deployed {self.new[:12]}"])

        self.controller.phases.clear()
        code_only = self.commit()
        self.controller.run()
        self.assertEqual([phase for phase, *_ in self.controller.phases], ["install", "test"])
        self.assertEqual(self.controller.selected()[1], self.controller.venvs / code_only)
        self.assertEqual(len(self.deps()), 1)

        self.controller.phases.clear()
        self.commit(requirements_lock="httpx==0.28.2\n")
        self.controller.run()
        self.assertEqual([phase for phase, *_ in self.controller.phases], ["deps", "install", "test"])
        self.assertEqual(len(self.deps()), 2)
        for version in ("3", "4", "5"):
            self.commit(requirements_lock=f"httpx==0.28.{version}\n")
            self.controller.run()
        self.assertEqual(len(self.deps()), 3)
        self.assertEqual(len(list(self.controller.releases.iterdir())), 3)

    def test_pyproject_fallback_and_lock_validation(self):
        self.commit(requirements_lock=None)
        files, inputs, key = self.controller.dependency_inputs(self.source)
        self.assertEqual(files, ["{inputs}/build.txt", "{inputs}/project.txt"])
        self.assertEqual(inputs["project.txt"], "httpx==0.28.1\npydantic>=2\npytest>=8\n")
        (self.source / "requirements.lock").write_text("httpx==1 \\\n    --hash=sha256:abc\n")
        files, _, locked = self.controller.dependency_inputs(self.source)
        self.assertEqual(files[0], "{source}/requirements.lock")
        self.assertNotEqual(key, locked)
        (self.source / "requirements.lock").write_text("--index-url https://example.invalid\nhttpx==1\n")
        with self.assertRaises(deploy.DeployError):
            self.controller.dependency_inputs(self.source)

    def test_dependent_restart_failure_alerts_without_rollback(self):
        self.controller.failure = "dependent"
        self.controller.run()
        self.assertEqual(self.controller.selected()[0].name, self.new)
        self.assertTrue(self.controller.active)
        self.assertIn("restarting dependent.service failed", self.controller.alerts[-1])
        self.assertNotIn("failed_sha", deploy.read_json(self.controller.status))

    def test_bootstrap_fresh_install_never_starts_service(self):
        root = self.base / "fresh"
        root.mkdir()
        fresh = FakeController(dataclasses.replace(self.config, root=str(root)))
        fresh.active = False
        fresh.initialize()
        with self.assertRaises(deploy.DeployError):
            fresh.bootstrap(self.new)
        (self.base / "state").mkdir()
        with self.assertRaises(deploy.DeployError):
            fresh.bootstrap("0" * 40)
        self.assertFalse(fresh.current.exists())
        fresh.bootstrap(self.new)
        self.assertEqual(fresh.selected(), (fresh.releases / self.new, fresh.venvs / self.new))
        self.assertFalse(fresh.active)
        fresh.bootstrap(self.new)
        fresh.active = True
        with self.assertRaises(deploy.DeployError):
            FakeController(fresh.c).bootstrap(self.new)


class LogAndConfigTests(unittest.TestCase):
    def controller(self, **changes):
        values = dict(
            name="example", repository="Owner/app", repo_url="https://github.com/Owner/app.git",
            service="example.service", root="/opt/example", state_dir="/var/lib/example",
            env_file="/etc/example/env", build_user="nobody", test_command=["{python}"])
        values.update(changes)
        config = deploy.Config(**values)
        config.validate()
        return deploy.Controller(config)

    def test_log_is_truncated_bounded_and_ends_with_failure_summary(self):
        controller = self.controller()
        script = ("import sys\n"
                  "for i in range(60000): print('ResourceWarning: unclosed noise line', i)\n"
                  "print('FAIL: test_offset (tests.test_bot.Poll.test_offset)')\n"
                  "print('AssertionError: 3 != 2')\nprint('Ran 648 tests in 30.0s')\n"
                  "print('FAILED (failures=1)')\nsys.exit(1)\n")
        with tempfile.TemporaryDirectory() as directory:
            log = pathlib.Path(directory) / "sha-test.log"
            log.write_text("stale previous run\n")
            with self.assertRaises(deploy.DeployError) as caught:
                controller.command([sys.executable, "-c", script], log=log, label="test abc")
            message = str(caught.exception)
            self.assertIn("test abc failed (exit 1)", message)
            self.assertIn("FAIL: test_offset", message)
            self.assertIn("FAILED (failures=1)", message)
            self.assertNotIn("unclosed noise", message)
            text = log.read_text()
            self.assertNotIn("stale previous run", text)
            self.assertLess(log.stat().st_size, deploy.LOG_HEAD_BYTES + deploy.LOG_TAIL_BYTES + 8192)
            self.assertIn("bytes omitted", text)
            self.assertTrue(text.rstrip().endswith("FAILED (failures=1)"))
            with self.assertRaises(deploy.DeployError) as caught:
                controller.command([sys.executable, "-c", "import time; print('start', flush=True); "
                                    "time.sleep(30)"], log=log, timeout=1, label="test slow")
            self.assertIn("test slow timed out after 1 s", str(caught.exception))

    def test_repository_url_rules(self):
        ssh = dict(repo_url="git@github.com:Owner/app.git", git_ssh_key="/etc/autodeploy/keys/app")
        self.controller(**ssh)
        self.controller(repo_url="ssh://git@github.com/Owner/app.git", git_ssh_key="/etc/autodeploy/keys/app")
        for bad in (dict(repo_url="git@github.com:Owner/app.git"),
                    dict(ssh, git_ssh_key="/home/user/.ssh/id_ed25519"),
                    dict(ssh, git_known_hosts="/tmp/known_hosts"),
                    dict(ssh, repo_url="git@evil.example:Owner/app.git"),
                    dict(ssh, repo_url="https://github.com/Owner/app.git"),
                    dict(ssh, git_ssh_key="/etc/autodeploy/keys/a;touch /tmp/x"),
                    dict(health_type="http", health_url="http://192.168.1.2:8787/health"),
                    dict(health_type="http", health_url="http://127.0.0.1:8787/health",
                         health_token_file="/etc/example/env"),
                    dict(restart_after=["example.service"]),
                    dict(backup_hook=["/opt/example/releases/x/hook.sh"]),
                    dict(install_mode="lock-or-pyproject"),
                    dict(install_mode="requirements", require_hashes=True),
                    dict(install_mode="lock-or-pyproject", app_install=True, require_hashes=True),
                    dict(install_mode="lock", lock_files=["dup.lock", "dup.lock"]),
                    dict(install_mode="lock", lock_file="../evil.lock")):
            with self.subTest(bad=bad), self.assertRaises(deploy.DeployError):
                self.controller(**bad)
        fixture = dict(root="/opt/autodeploy-test/private", service="autodeploy-fake-private.service",
                       state_dir="/opt/autodeploy-test/state", env_file="/opt/autodeploy-test/fake.env",
                       maintenance_lock="/opt/autodeploy-test/lock", ci_gate=False,
                       repo_url="ssh://git@localhost/opt/autodeploy-test/private.git",
                       git_ssh_key="/opt/autodeploy-test/key", git_known_hosts="/opt/autodeploy-test/kh")
        self.controller(**fixture)
        with self.assertRaises(deploy.DeployError):
            self.controller(**dict(fixture, repo_url="ssh://git@localhost/srv/private.git"))

    def test_sandbox_escapes_dollars_from_systemd_expansion(self):
        with tempfile.TemporaryDirectory() as directory:
            config = deploy.Config(name="example", repository="Owner/app", repo_url="x",
                                   service="example.service", root=directory, state_dir="/var/lib/example",
                                   env_file="/etc/example/env", build_user="nobody", test_command=["x"],
                                   test_env={"PRICE": "$5"})
            controller = deploy.Controller(config)
            for path in (controller.logs, controller.root / "scratch"):
                path.mkdir()
            source = pathlib.Path(directory) / "src"
            source.mkdir()
            builder = mock.Mock(pw_uid=os.getuid(), pw_gid=os.getgid())
            with mock.patch.object(deploy.pwd, "getpwnam", return_value=builder), \
                    mock.patch.object(deploy, "set_owner"), mock.patch.object(deploy.os, "chown"), \
                    mock.patch.object(controller, "finish_build"), \
                    mock.patch.object(controller, "command") as command:
                controller.sandbox(["/bin/bash", "-euc", deploy.BUILD_VENV, "name", "{source}/r.txt"],
                                   source, "a" * 40, "build")
        args = command.call_args.args[0]
        payload = args[args.index("/usr/bin/env"):]
        self.assertTrue(all("$" not in arg.replace("$$", "") for arg in payload))
        restored = [arg.replace("$$", "$") for arg in payload]
        self.assertIn(deploy.BUILD_VENV, restored)
        self.assertIn("PRICE=$5", restored)
        self.assertTrue(restored[-1].endswith("/source/r.txt"))

    def test_shipped_configs_validate_without_service_runtime_test_env(self):
        directory = pathlib.Path(__file__).resolve().parent
        configs = {}
        for name in ("pisobot", "flightwatch"):
            config = deploy.Config(**json.loads((directory / f"{name}.conf").read_text()))
            config.validate()
            configs[name] = config
        # STORAGE=local in the sandbox changed import-time config and broke 3+ app tests.
        self.assertNotIn("STORAGE", json.loads((directory / "pisobot.conf").read_text())["test_env"])
        self.assertEqual(configs["pisobot"].install_mode, "lock")
        self.assertEqual(configs["pisobot"].locks(), ["requirements.lock", "requirements-extract.lock"])
        self.assertTrue(configs["pisobot"].require_hashes)
        self.assertTrue(configs["pisobot"].only_binary)
        self.assertEqual(configs["flightwatch"].install_mode, "lock")
        self.assertTrue(configs["flightwatch"].require_hashes)
        self.assertTrue(configs["flightwatch"].only_binary)

    def test_repository_locks_match_direct_requirements_and_controller_rules(self):
        repo = pathlib.Path(__file__).resolve().parents[3]
        directory = pathlib.Path(__file__).resolve().parent
        config = deploy.Config(**json.loads((directory / "pisobot.conf").read_text()))
        config.validate()
        controller = deploy.Controller(config)
        with mock.patch.object(controller, "python_version", return_value=(3, 13, "aarch64")):
            files, inputs, _ = controller.dependency_inputs(repo)
        self.assertEqual(files, ["{source}/requirements.lock", "{source}/requirements-extract.lock"])
        self.assertEqual(inputs, {})
        self.assertEqual(controller.pip_options(),
                         ["--require-hashes", "--no-deps", "--only-binary=:all:"])

        def parse_manifest(path):
            reqs = {}
            for raw in path.read_text().splitlines():
                line = raw.split("#", 1)[0].strip()
                if not line:
                    continue
                if ">=" in line:
                    pkg, minimum = line.split(">=", 1)
                    reqs[deploy.normalize_pkg(pkg)] = tuple(int(x) for x in minimum.split("."))
                else:
                    reqs[deploy.normalize_pkg(line)] = ()
            return reqs

        def parse_pins(path):
            pins, current = {}, []
            for raw in path.read_text().splitlines():
                stripped = raw.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                if stripped.endswith("\\"):
                    current.append(stripped[:-1].strip())
                else:
                    current.append(stripped)
                    tokens = " ".join(current).split()
                    pkg, version = tokens[0].split("==", 1)
                    pins[deploy.normalize_pkg(pkg)] = (version, tuple(tokens[1:]))
                    current = []
            return pins

        base_reqs = parse_manifest(repo / "requirements.txt")
        ext_reqs = parse_manifest(repo / "requirements-extract.txt")
        base_pins = parse_pins(repo / "requirements.lock")
        ext_pins = parse_pins(repo / "requirements-extract.lock")
        for pkg, minimum in base_reqs.items():
            self.assertIn(pkg, base_pins)
            if minimum:
                actual = tuple(int(x) for x in base_pins[pkg][0].split(".")[:len(minimum)])
                self.assertGreaterEqual(actual, minimum)
        for pkg in ext_reqs:
            self.assertIn(pkg, ext_pins)
        for shared in set(base_pins) & set(ext_pins):
            self.assertEqual(base_pins[shared], ext_pins[shared],
                             f"Shared package {shared} diverges across lock files")

    def test_ssh_git_environment_and_tolerant_ls_remote(self):
        controller = self.controller(repo_url="git@github.com:Owner/app.git",
                                     git_ssh_key="/etc/autodeploy/keys/app")
        env = controller.git_env()
        ssh = env["GIT_SSH_COMMAND"].split()
        for option in ("IdentitiesOnly=yes", "StrictHostKeyChecking=yes", "BatchMode=yes",
                       "UserKnownHostsFile=/etc/autodeploy/known_hosts", "GlobalKnownHostsFile=/dev/null"):
            self.assertIn(option, ssh)
        self.assertEqual(ssh[ssh.index("-i") + 1], "/etc/autodeploy/keys/app")
        self.assertEqual(env["GIT_ALLOW_PROTOCOL"], "file:ssh")
        sha = "a" * 40
        with mock.patch.object(controller, "command",
                               return_value=f"Warning: noise\n{sha}\trefs/heads/main\n") as command:
            self.assertEqual(controller.head(), sha)
        self.assertEqual(command.call_args.kwargs["env"]["GIT_SSH_COMMAND"], env["GIT_SSH_COMMAND"])


HASH_A = "a" * 64
HASH_B = "b" * 64
HASH_C = "c" * 64


class LockInstallTests(TransactionBase):
    extra = {
        "install_mode": "lock",
        "lock_files": ["requirements.lock", "requirements-extract.lock"],
        "require_hashes": True,
        "only_binary": True,
    }

    def setUp(self):
        super().setUp()
        # Adopt hashed locks on baseline too so unchanged-lock reuse can be observed cleanly.
        self.write_locks(f"requests==2.34.2 --hash=sha256:{HASH_A}\n",
                         f"anthropic==2.18.0 --hash=sha256:{HASH_B}\n")
        self.old = git(self.source, "rev-parse", "HEAD")
        self.adopt_baseline()
        self.new = self.commit()

    def write_locks(self, main_lock, extract_lock):
        for path, value in ((self.source / "requirements.lock", main_lock),
                            (self.source / "requirements-extract.lock", extract_lock)):
            path.unlink(missing_ok=True) if value is None else path.write_text(value)
        git(self.source, "add", "-A")
        git(self.source, "commit", "-m", "update locks")
        return git(self.source, "rev-parse", "HEAD")

    def test_unchanged_locks_reuse_venv_and_changed_lock_builds_with_hash_flags(self):
        self.controller.run()
        self.assertEqual(self.controller.selected()[0].name, self.new)
        self.assertEqual(self.controller.selected()[1], self.root / "venv")
        self.assertFalse(any(phase == "build" for phase, _ in self.controller.commands))

        self.controller.commands.clear()
        changed = self.write_locks(f"requests==2.34.2 --hash=sha256:{HASH_A}\n",
                                   f"anthropic==2.18.1 \\\n    --hash=sha256:{HASH_C}\n")
        self.controller.run()
        self.assertEqual(self.controller.selected()[1], self.controller.venvs / changed)
        build_cmds = [cmd for phase, cmd in self.controller.commands if phase == "build"]
        self.assertEqual(len(build_cmds), 1)
        tail = build_cmds[0][5:]
        self.assertEqual(tail, [
            "--require-hashes", "--no-deps", "--only-binary=:all:", "--",
            "{source}/requirements.lock", "{source}/requirements-extract.lock",
        ])

    def test_missing_or_malformed_lock_refuses_build(self):
        self.write_locks(f"requests==2.34.2 --hash=sha256:{HASH_A}\n", None)
        with self.assertRaisesRegex(deploy.DeployError, "Missing lock file requirements-extract.lock"):
            self.controller.run()
        self.assertEqual(self.controller.selected()[0].name, self.old)

        for bad in (
            "# empty lock\n",
            "requests==2.34.2\n",
            f"requests>=2.31 --hash=sha256:{HASH_A}\n",
            f"requests==2.34.2 --hash=md5:{HASH_A[:32]}\n",
            f"requests @ https://evil.example/r.whl --hash=sha256:{HASH_A}\n",
            f"--index-url https://evil.example/simple\nrequests==2.34.2 --hash=sha256:{HASH_A}\n",
            f"requests==2.34.2 --extra-index-url https://evil.example --hash=sha256:{HASH_A}\n",
            f"requests==2.34.2 --hash=sha256:{HASH_A} extra==1.0\n",
            f"requests==2.34.2 \\\n    --hash=sha256:{HASH_A} \\\n",
        ):
            with self.subTest(bad=bad):
                self.write_locks(bad, f"anthropic==2.18.0 --hash=sha256:{HASH_B}\n")
                with self.assertRaises(deploy.DeployError):
                    self.controller.run()
                self.assertEqual(self.controller.selected()[0].name, self.old)

    def test_layered_lock_mode_supports_unhashed_and_enforces_hashed_build_backend(self):
        with tempfile.TemporaryDirectory() as directory:
            target = pathlib.Path(directory)
            (target / "pyproject.toml").write_text(PYPROJECT)
            unhashed_cfg = deploy.Config(
                name="example", repository="example/app", repo_url="https://github.com/example/app.git",
                service="example.service", root="/opt/example", state_dir="/var/lib/example",
                env_file="/etc/example/env", build_user="nobody", test_command=["{python}"],
                install_mode="lock", lock_file="requirements.lock",
                require_hashes=False, only_binary=False, app_install=True)
            unhashed_cfg.validate()
            unhashed = FakeController(unhashed_cfg)
            with self.assertRaisesRegex(deploy.DeployError, "Missing lock file requirements.lock"):
                unhashed.dependency_inputs(target)
            (target / "requirements.lock").write_text("httpx==0.28.1\n")
            files, inputs, unhashed_key = unhashed.dependency_inputs(target)
            self.assertEqual(files, ["{source}/requirements.lock", "{inputs}/build.txt"])
            self.assertEqual(inputs, {"build.txt": "setuptools>=68\n"})
            self.assertEqual(unhashed.pip_options(), ["--no-deps"])

            hashed_cfg = dataclasses.replace(unhashed_cfg, require_hashes=True)
            hashed_cfg.validate()
            hashed = FakeController(hashed_cfg)
            with self.assertRaises(deploy.DeployError):
                hashed.dependency_inputs(target)
            (target / "requirements.lock").write_text(f"httpx==0.28.1 --hash=sha256:{HASH_A}\n")
            with self.assertRaisesRegex(deploy.DeployError, "missing build-system requirements: setuptools"):
                hashed.dependency_inputs(target)
            (target / "requirements.lock").write_text(
                f"httpx==0.28.1 --hash=sha256:{HASH_A}\nsetuptools==75.0.0 --hash=sha256:{HASH_B}\n")
            files, inputs, hashed_key = hashed.dependency_inputs(target)
            self.assertEqual(files, ["{source}/requirements.lock"])
            self.assertEqual(inputs, {})
            self.assertEqual(hashed.pip_options(), ["--require-hashes", "--no-deps"])
            self.assertNotEqual(unhashed_key, hashed_key)

    def test_build_venv_script_forwards_pip_options_and_checks(self):
        with tempfile.TemporaryDirectory() as directory:
            base = pathlib.Path(directory)
            log = base / "calls.jsonl"
            fake_vpy_body = (
                f"#!{sys.executable}\n"
                "import json, sys\n"
                f"with open({str(log)!r}, 'a') as fh:\n"
                "    fh.write(json.dumps(sys.argv[1:]) + '\\n')\n"
            )
            fake_sys_py = base / "sys-python3"
            fake_sys_py.write_text(
                f"#!{sys.executable}\n"
                "import pathlib, sys\n"
                "assert sys.argv[1:3] == ['-m', 'venv']\n"
                "venv = pathlib.Path(sys.argv[3])\n"
                "(venv / 'bin').mkdir(parents=True, exist_ok=True)\n"
                "vpy = venv / 'bin/python'\n"
                f"vpy.write_text({fake_vpy_body!r})\n"
                "vpy.chmod(0o755)\n"
            )
            fake_sys_py.chmod(0o755)
            script = deploy.BUILD_VENV.replace("/usr/bin/python3", str(fake_sys_py))
            venv = base / "venv"
            subprocess.run(
                ["/bin/bash", "-euc", script, "autodeploy-build", str(venv),
                 "--require-hashes", "--no-deps", "--only-binary=:all:", "--", "/src/a.lock", "/src/b.lock"],
                check=True)
            calls = [json.loads(line) for line in log.read_text().splitlines()]
            self.assertEqual(calls, [
                ["-m", "pip", "install", "--no-input", "--require-hashes", "--no-deps",
                 "--only-binary=:all:", "-r", "/src/a.lock", "-r", "/src/b.lock"],
                ["-m", "pip", "check"],
            ])


class HttpHealthTests(unittest.TestCase):
    def setUp(self):
        import http.server
        import threading
        state = self.state = {"body": {"ok": True, "blocked_until": None}, "paths": [], "auth": []}

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                state["paths"].append(self.path)
                state["auth"].append(self.headers.get("Authorization"))
                if self.path == "/redirect":
                    self.send_response(302)
                    self.send_header("Location", "/health")
                    self.end_headers()
                    return
                data = json.dumps(state["body"]).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.env = pathlib.Path(self.temp.name) / "app.env"
        self.env.write_text("FW_TELEGRAM_TOKEN=other-secret\nFW_API_TOKEN='health-secret'\n")
        self.env.chmod(0o600)
        secure = mock.patch.object(deploy, "secure")
        secure.start()
        self.addCleanup(secure.stop)

    def controller(self, path="/health"):
        return deploy.Controller(deploy.Config(
            name="example", repository="Owner/app", repo_url="https://github.com/Owner/app.git",
            service="example.service", root="/opt/example", state_dir="/var/lib/example",
            env_file=str(self.env), build_user="nobody", test_command=["{python}"],
            health_type="http", health_url=f"http://127.0.0.1:{self.server.server_port}{path}",
            health_token_file=str(self.env), health_token_key="FW_API_TOKEN",
            health_expect={"ok": True, "blocked_until": None}, health_stable_seconds=2, health_timeout=30))

    def test_token_sent_directly_to_loopback_and_expectations_enforced(self):
        controller = self.controller()
        token = controller.health_token()
        proxies = {"http_proxy": "http://127.0.0.1:9", "HTTP_PROXY": "http://127.0.0.1:9", "no_proxy": ""}
        with mock.patch.dict(os.environ, proxies):
            self.assertEqual(controller.http_healthy(token), (True, "healthy"))
            self.state["body"] = {"ok": True, "blocked_until": "2026-12-10T00:00:00Z"}
            self.assertEqual(controller.http_healthy(token), (False, "blocked_until is not null"))
            self.state["body"] = {"ok": 1, "blocked_until": None}
            self.assertFalse(controller.http_healthy(token)[0])
            self.state["body"] = {"ok": True}
            self.assertFalse(controller.http_healthy(token)[0])
        self.assertEqual(set(self.state["auth"]), {"Bearer health-secret"})
        self.env.chmod(0o640)
        with self.assertRaises(deploy.DeployError):
            controller.health_token()

    def test_redirects_are_not_followed_and_errors_hide_token(self):
        controller = self.controller("/redirect")
        healthy, reason = controller.http_healthy("health-secret")
        self.assertEqual((healthy, reason), (False, "HTTP 302"))
        self.assertEqual(self.state["paths"], ["/redirect"])
        props = {"ActiveState": "active", "MainPID": "42", "InvocationID": "unique", "NRestarts": "2"}
        with mock.patch.object(controller, "properties", return_value=props), \
                mock.patch.object(controller, "command"), \
                mock.patch.object(deploy.time, "sleep"), \
                mock.patch.object(deploy.time, "monotonic", side_effect=[0] + list(range(0, 400))):
            with self.assertRaises(deploy.DeployError) as caught:
                controller.start_health()
        self.assertIn("last: HTTP 302", str(caught.exception))
        self.assertNotIn("health-secret", str(caught.exception))

    def test_stable_health_with_unchanged_restart_counter(self):
        controller = self.controller()
        props = {"ActiveState": "active", "MainPID": "42", "InvocationID": "unique", "NRestarts": "2"}
        with mock.patch.object(controller, "properties", return_value=props), \
                mock.patch.object(controller, "command"), \
                mock.patch.object(deploy.time, "sleep"), \
                mock.patch.object(deploy.time, "monotonic", side_effect=range(0, 400)):
            controller.start_health()
        restarted = [props, props, dict(props, NRestarts="3")]
        with mock.patch.object(controller, "properties", side_effect=restarted), \
                mock.patch.object(controller, "command"), \
                mock.patch.object(deploy.time, "sleep"), \
                mock.patch.object(deploy.time, "monotonic", side_effect=range(0, 400)):
            with self.assertRaises(deploy.DeployError):
                controller.start_health()


if __name__ == "__main__":
    unittest.main()
