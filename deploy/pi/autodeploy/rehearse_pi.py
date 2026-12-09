#!/usr/bin/env python3
"""Destructive ONLY to this script's new /opt/autodeploy-test fixture and fake units."""

import dataclasses
import io
import json
import os
import pathlib
import pwd
import secrets
import shutil
import socket
import subprocess
import sys
import time
import unittest
import urllib.parse as urllib_parse
from unittest import mock

import ci_gate
import deploy


ROOT = pathlib.Path("/opt/autodeploy-test")
WATCH = "autodeploy-fake-watch.service"
RECOVER = "autodeploy-fake-recover.service"
UNITS = [pathlib.Path("/etc/systemd/system") / name for name in (WATCH, RECOVER)]
FW = "autodeploy-fake-fw.service"
FW_RECOVER = "autodeploy-fake-fwrecover.service"
DEPENDENT = "autodeploy-fake-dependent.service"
SSHD = "autodeploy-fake-sshd.service"
FW_UNITS = [pathlib.Path("/etc/systemd/system") / name for name in (FW, FW_RECOVER, DEPENDENT)]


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

        (self.repo / "requirements.txt").write_text("iniconfig>=2\n")
        second = self.commit()
        self.run_controller()
        self.assertEqual(self.controller.selected()[1], self.app / "venvs" / second)
        # Regression: systemd once expanded ${...} in the build script and skipped pip install.
        command(self.controller.selected()[1] / "bin/python", "-c", "import iniconfig")
        for tree in (self.controller.selected()[0], self.controller.selected()[1]):
            self.assertEqual(tree.stat().st_uid, 0)
            self.assertEqual(tree.stat().st_mode & 0o777, 0o755)
        print("SCENARIO permanent new venv with real package + root ownership/umask: PASS")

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


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


FAKE_FW = """import fcntl, http.server, json, os, pathlib, sys
import iniconfig  # provided only by the shared dependency venv
BLOCKED = None
lock = open(pathlib.Path(os.environ["FW_STATE_DIR"], "running.lock"), "w")
try:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    sys.exit("old process still running: stop-then-start was violated")
TOKEN = os.environ["FW_API_TOKEN"]
class Health(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != "/health":
            return self.send_error(404)
        if self.headers.get("Authorization") != "Bearer " + TOKEN:
            return self.send_error(401)
        body = json.dumps({"ok": True, "blocked_until": BLOCKED}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *args):
        pass
http.server.ThreadingHTTPServer(("127.0.0.1", int(os.environ["FW_API_PORT"])), Health).serve_forever()
"""

FAKE_FW_TEST = """import os, pathlib, socket, sys
import pytest
def test_isolation():
    assert os.geteuid() != 0
    assert "FW_API_TOKEN" not in os.environ and "FAKE_LEAK" not in os.environ
    assert os.environ["FW_STATE_DIR"].startswith("/opt/autodeploy-test/fw/scratch/")
    assert sys.version_info >= (3, 13)
    import fakefw, iniconfig
    assert "/opt/autodeploy-test/fw/venvs/" in fakefw.__file__ or fakefw.__file__.startswith(os.getcwd())
    for secret in ("/opt/autodeploy-test/fw.env", "/opt/autodeploy-test/fwstate/running.lock",
                   "/opt/autodeploy-test/ssh/deploy_key"):
        with pytest.raises(PermissionError):
            pathlib.Path(secret).read_bytes()
    with pytest.raises(OSError):
        socket.create_connection(("1.1.1.1", 53), timeout=3)
"""


class FlightWatchRehearsal(unittest.TestCase):
    """Private SSH repo, no CI gate, lock-or-pyproject layered venvs, token HTTP health, dependents."""

    def setUp(self):
        self.assertEqual(os.geteuid(), 0)
        if sys.version_info < (3, 13):
            self.skipTest("FlightWatch needs Python 3.13+")
        self.assertFalse(ROOT.exists(), "Refuse to overwrite another pane's fixture")
        self.assertTrue(all(not path.exists() for path in FW_UNITS), "Fake unit names already exist")
        self.assertNotEqual(subprocess.run(["systemctl", "cat", SSHD], capture_output=True).returncode, 0)
        os.umask(0o022)
        ROOT.mkdir(mode=0o755)
        (ROOT / ".owned-fixture").write_text("pisobot-autodeploy-rehearsal\n")
        self.addCleanup(self.cleanup_fixture)
        self.alerts = []
        self.token = secrets.token_urlsafe(32)
        self.port = free_port()
        (ROOT / "fwstate").mkdir(mode=0o700)
        daemon = pwd.getpwnam("daemon")
        os.chown(ROOT / "fwstate", daemon.pw_uid, daemon.pw_gid)
        env = ROOT / "fw.env"
        env.touch(mode=0o600)
        env.write_text(f"FW_API_TOKEN={self.token}\nFW_API_PORT={self.port}\n"
                       "FW_TELEGRAM_TOKEN=fixture-not-real\nFW_TELEGRAM_CHAT_ID=1\n")
        self.start_sshd()
        self.repo = ROOT / "fwrepo"
        self.repo.mkdir()
        command("git", "-C", self.repo, "init", "-b", "main")
        command("git", "-C", self.repo, "config", "user.name", "Fixture")
        command("git", "-C", self.repo, "config", "user.email", "fixture@example.invalid")
        (self.repo / ".gitignore").write_text("__pycache__/\nbuild/\n*.egg-info/\n")
        (self.repo / "pyproject.toml").write_text(
            '[build-system]\nrequires = ["setuptools>=61"]\nbuild-backend = "setuptools.build_meta"\n'
            '[project]\nname = "fakefw"\nversion = "0.1"\nrequires-python = ">=3.13"\n'
            'dependencies = ["iniconfig>=2"]\n[project.optional-dependencies]\ntest = ["pytest>=8"]\n'
            '[tool.setuptools]\npackages = ["fakefw"]\n')
        (self.repo / "fakefw").mkdir()
        (self.repo / "fakefw/__init__.py").write_text("")
        (self.repo / "tests").mkdir()
        (self.repo / "tests/test_fw.py").write_text(FAKE_FW_TEST)
        self.write_app()
        first = self.commit()
        self.config = deploy.Config(
            name="autodeploy-fakefw", repository="example/fakefw",
            repo_url=f"ssh://root@localhost:{self.ssh_port}{self.repo}",
            git_ssh_key=str(ROOT / "ssh/deploy_key"), git_known_hosts=str(ROOT / "ssh/known_hosts"),
            ci_gate=False, service=FW, root=str(ROOT / "fw"), state_dir=str(ROOT / "fwstate"),
            env_file=str(env), state_env="FW_STATE_DIR", build_user="nobody",
            install_mode="lock-or-pyproject", lock_file="requirements.lock", pyproject_extras=["test"],
            app_install=True, python_min="3.13",
            test_command=["{python}", "-m", "pytest", "-q", "-p", "no:cacheprovider"],
            backup_hook=None, maintenance_lock=str(ROOT / "fw.lock"), min_free_bytes=0,
            health_type="http", health_url=f"http://127.0.0.1:{self.port}/health",
            health_token_file=str(env), health_token_key="FW_API_TOKEN",
            health_expect={"ok": True, "blocked_until": None}, health_stable_seconds=3,
            health_timeout=20, restart_after=[DEPENDENT], alert_env_file=str(env),
            alert_token_key="FW_TELEGRAM_TOKEN", alert_chat_key="FW_TELEGRAM_CHAT_ID",
            command_timeout=900, test_timeout=600, build_timeout=1800,
        )
        (ROOT / "fw").mkdir(mode=0o755)
        self.config_path = ROOT / "fw.conf"
        self.config_path.write_text(json.dumps(dataclasses.asdict(self.config)))
        self.controller = deploy.Controller(deploy.Config.load(self.config_path))
        code = pathlib.Path(__file__).resolve().parent / "deploy.py"
        FW_UNITS[1].write_text(
            "[Service]\nType=oneshot\nRemainAfterExit=yes\n"
            f"ExecStart=/usr/bin/python3 {code} --config {self.config_path} recover --boot\n")
        FW_UNITS[0].write_text(
            f"[Unit]\nRequires={FW_RECOVER}\nAfter={FW_RECOVER}\n"
            "[Service]\nType=simple\nUser=daemon\nGroup=daemon\n"
            f"EnvironmentFile={env}\nEnvironment=FW_STATE_DIR={ROOT}/fwstate\n"
            f"WorkingDirectory={ROOT}/fw/current\n"
            f"ExecStart={ROOT}/fw/runtime-venv/bin/python -m fakefw\n"
            "Environment=PYTHONDONTWRITEBYTECODE=1\nRestart=on-failure\nRestartSec=1\n"
            "[Install]\nWantedBy=multi-user.target\n")
        FW_UNITS[2].write_text(
            "[Service]\nType=exec\nUser=daemon\n"
            f"ExecStartPre=/bin/sh -c 'test ! -e {ROOT}/dependent-fail'\n"
            f"ExecStart={ROOT}/fw/runtime-venv/bin/python -c "
            "'import fakefw, iniconfig, time; time.sleep(10**6)'\n")
        command("systemctl", "daemon-reload")
        with self.controller.lock():
            self.controller.initialize()
            self.controller.bootstrap(first)
        self.assertEqual(self.controller.properties()["MainPID"], "0")
        print("SCENARIO bootstrap over private SSH from pyproject, service untouched: PASS")
        command("systemctl", "enable", "--now", FW)
        command("systemctl", "start", DEPENDENT)
        self.controller.start_health()
        self.telegram = mock.patch.object(deploy.urllib.request, "urlopen", side_effect=self.fake_telegram)
        self.telegram.start()
        self.addCleanup(self.telegram.stop)

    def start_sshd(self):
        ssh = ROOT / "ssh"
        ssh.mkdir(mode=0o700)
        for name in ("host_key", "deploy_key"):
            command("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", f"fixture-{name}", "-f", ssh / name)
        (ssh / "authorized_keys").write_text((ssh / "deploy_key.pub").read_text())
        self.ssh_port = free_port()
        (ssh / "known_hosts").write_text(
            f"[localhost]:{self.ssh_port} " + " ".join((ssh / "host_key.pub").read_text().split()[:2]) + "\n")
        (ssh / "sshd_config").write_text(
            f"ListenAddress 127.0.0.1:{self.ssh_port}\nHostKey {ssh}/host_key\n"
            f"AuthorizedKeysFile {ssh}/authorized_keys\nPermitRootLogin prohibit-password\n"
            "PasswordAuthentication no\nKbdInteractiveAuthentication no\nAllowUsers root\n"
            "PidFile none\nUsePAM no\n")
        self.made_run_sshd = not pathlib.Path("/run/sshd").exists()
        if self.made_run_sshd:
            pathlib.Path("/run/sshd").mkdir(mode=0o755)
        command("systemd-run", "--quiet", f"--unit={SSHD}", "--service-type=exec",
                "/usr/sbin/sshd", "-D", "-e", "-f", ssh / "sshd_config")
        for _ in range(50):
            with socket.socket() as probe:
                if probe.connect_ex(("127.0.0.1", self.ssh_port)) == 0:
                    return
            time.sleep(0.2)
        self.fail("fixture sshd did not start")

    def cleanup_fixture(self):
        if not ROOT.exists():
            return
        if (ROOT / ".owned-fixture").read_text() != "pisobot-autodeploy-rehearsal\n":
            raise RuntimeError("Refuse to remove an unknown fixture")
        for args in (("systemctl", "disable", "--now", FW), ("systemctl", "stop", DEPENDENT, FW_RECOVER)):
            subprocess.run(args, capture_output=True)
        subprocess.run(["systemctl", "stop", SSHD], capture_output=True)
        if getattr(self, "made_run_sshd", False):
            shutil.rmtree("/run/sshd", ignore_errors=True)
        if (ROOT / "fw.conf").exists():
            deploy.Controller(deploy.Config.load(ROOT / "fw.conf")).finish_build()
        logs = ROOT / "fw/deploy-logs"
        if not getattr(self, "_fixture_success", False) and logs.is_dir():
            for path in sorted(logs.glob("*.log")):
                text = path.read_text()
                print(f"FAKE LOG {path.name}\n{text if len(text) < 9000 else text[:3000] + ' ... ' + text[-6000:]}",
                      flush=True)
        for path in FW_UNITS:
            path.unlink(missing_ok=True)
        command("systemctl", "daemon-reload")
        subprocess.run(["systemctl", "reset-failed", FW, DEPENDENT, FW_RECOVER, SSHD], capture_output=True)
        shutil.rmtree(ROOT)

    def write_app(self, blocked=None, version="1"):
        (self.repo / "fakefw/__main__.py").write_text(
            FAKE_FW.replace("BLOCKED = None", f"BLOCKED = {blocked!r}") + f"# version {version}\n")

    def commit(self):
        command("git", "-C", self.repo, "add", "-A")
        command("git", "-C", self.repo, "commit", "-m", "fixture change")
        return command("git", "-C", self.repo, "rev-parse", "HEAD")

    def fake_telegram(self, request, timeout=None):
        self.alerts.append(urllib_parse.parse_qs(request.data.decode())["text"][0])
        return io.BytesIO(b'{"ok":true}')

    def run_controller(self):
        with self.controller.lock():
            self.controller.initialize()
            self.controller.run()

    def deps(self):
        return sorted(path.name for path in self.controller.venvs.glob("deps-*"))

    def started(self, unit):
        return command("systemctl", "show", unit, "-p", "ActiveEnterTimestampMonotonic", "--value")

    def test_flightwatch_flow(self):
        os.environ["FAKE_LEAK"] = "must-not-reach-candidate"
        self.addCleanup(os.environ.pop, "FAKE_LEAK", None)
        deps = self.deps()
        self.assertEqual(len(deps), 1)
        venv = self.controller.selected()[1]
        layer = next(venv.glob("lib/python3.*/site-packages/_autodeploy_deps.pth")).read_text()
        self.assertTrue(layer.startswith(f"{self.controller.venvs / deps[0]}/lib/python3."), layer)
        for path in [self.controller.venvs / deps[0], *(self.controller.venvs / deps[0]).rglob("*")]:
            if not path.is_symlink():
                wanted = 0o055 if path.is_dir() else 0o044
                self.assertEqual(path.stat().st_mode & wanted, wanted, path)

        self.write_app(version="2")
        second = self.commit()
        dependent = self.started(DEPENDENT)
        self.run_controller()
        self.assertEqual(self.controller.selected()[0].name, second)
        self.assertEqual(self.deps(), deps)
        self.assertNotEqual(self.started(DEPENDENT), dependent)
        self.assertEqual(self.controller.properties()["NRestarts"], "0")
        print("SCENARIO app-only change: deps venv reused, own app venv, dependent restarted: PASS")

        frozen = command(self.controller.venvs / deps[0] / "bin/python", "-m", "pip", "freeze",
                         "--exclude", "pip", "--exclude", "setuptools")
        (self.repo / "requirements.lock").write_text(frozen + "\n")
        third = self.commit()
        self.run_controller()
        self.assertEqual(self.controller.selected()[0].name, third)
        self.assertEqual(len(self.deps()), 2)
        print("SCENARIO pinned requirements.lock takes over: new deps venv, deploy healthy: PASS")

        self.write_app(blocked="2099-01-01T00:00:00Z", version="3")
        bad = self.commit()
        with self.assertRaises(deploy.DeployError):
            self.run_controller()
        self.assertEqual(self.controller.selected()[0].name, third)
        self.assertEqual(deploy.read_json(self.controller.status)["failed_sha"], bad)
        self.assertIn("blocked_until", self.alerts[-1])
        self.run_controller()
        self.controller.start_health()
        print("SCENARIO HTTP health blocked_until != null: rollback + failed SHA suppressed: PASS")

        (ROOT / "dependent-fail").touch()
        self.write_app(version="4")
        fourth = self.commit()
        self.run_controller()
        self.assertEqual(self.controller.selected()[0].name, fourth)
        self.assertIn(f"restarting {DEPENDENT} failed; app kept", self.alerts[-1])
        self.controller.start_health()
        print("SCENARIO dependent restart failure alerts, FlightWatch kept: PASS")

        log = self.controller.logs / f"{fourth}-test.log"
        text = log.read_text()
        self.assertIn(f"==== AUTODEPLOY test {fourth[:12]} succeeded", text)
        self.assertIn("1 passed", text)
        for path in [*self.controller.logs.iterdir(), *self.controller.meta.iterdir()]:
            self.assertNotIn(self.token, path.read_text(errors="replace"), path)
        self.assertTrue(all(self.token not in alert for alert in self.alerts))
        print("SCENARIO per-phase bounded logs with summary, token never logged: PASS")
        self._fixture_success = True


if __name__ == "__main__":
    try:
        result = unittest.main(exit=False)
        sys.exit(0 if result.result.wasSuccessful() else 1)
    finally:
        if ROOT.exists() and (ROOT / ".owned-fixture").is_file():
            if (ROOT / "fw.conf").exists():
                FlightWatchRehearsal("test_flightwatch_flow").cleanup_fixture()
            else:
                PiRehearsal("test_complete_flow").cleanup_fixture()
