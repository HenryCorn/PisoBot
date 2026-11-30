#!/usr/bin/env python3
"""Root-installed, pull-based deployment controller. Candidate code never runs as root."""

import argparse
import contextlib
import dataclasses
import fcntl
import json
import os
import pathlib
import pwd
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

import ci_gate


BASE_ENV = {
    "PATH": "/usr/local/bin:/usr/bin:/bin",
    "HOME": "/nonexistent",
    "LANG": "C.UTF-8",
    "PYTHONDONTWRITEBYTECODE": "1",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_TERMINAL_PROMPT": "0",
    "PIP_DISABLE_PIP_VERSION_CHECK": "1",
}
BUILD_VENV = '''
/usr/bin/python3 -m venv "$1"
venv="$1"
shift
requirements=()
for filename in "$@"; do requirements+=(-r "$filename"); done
if (( ${#requirements[@]} )); then
    "$venv/bin/python" -m pip install "${requirements[@]}"
fi
"$venv/bin/python" -m pip check
'''


class DeployError(Exception):
    pass


def secure(path, directory=False):
    """Reject service-writable controller inputs, including symlinked parents."""
    path = pathlib.Path(path)
    for item in (path, *path.parents):
        info = item.lstat()
        if (stat.S_ISLNK(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022
                or (item != path and not stat.S_ISDIR(info.st_mode))):
            raise DeployError(f"Not root-controlled: {item}")
    info = path.stat()
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if not expected(info.st_mode):
        raise DeployError(f"Unexpected path type: {path}")


def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def save_json(path, data):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as handle:
        temporary = pathlib.Path(handle.name)
        try:
            json.dump(data, handle, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
            os.replace(temporary, path)
            fsync_dir(path.parent)
        finally:
            temporary.unlink(missing_ok=True)


def read_json(path, default=None):
    if not path.exists() and not path.is_symlink():
        return {} if default is None else default
    secure(path)
    try:
        value = json.loads(path.read_text())
    except (ValueError, OSError) as exc:
        raise DeployError(f"Cannot read controller state: {path}") from exc
    if not isinstance(value, dict):
        raise DeployError(f"Invalid controller state: {path}")
    return value


def switch(link, target):
    temporary = link.with_name("." + link.name + "-" + uuid.uuid4().hex)
    try:
        temporary.symlink_to(target)
        os.replace(temporary, link)
        fsync_dir(link.parent)
    finally:
        temporary.unlink(missing_ok=True)


def set_owner(tree, uid, gid):
    for directory, dirs, files in os.walk(tree, followlinks=False):
        for name in ["", *dirs, *files]:
            path = pathlib.Path(directory) / name
            info = path.lstat()
            if info.st_uid != uid or info.st_gid != gid:
                os.chown(path, uid, gid, follow_symlinks=False)
            if not stat.S_ISLNK(info.st_mode):
                mode = 0o755 if stat.S_ISDIR(info.st_mode) or info.st_mode & 0o111 else 0o644
                if stat.S_IMODE(info.st_mode) != mode:
                    os.chmod(path, mode)


def sync_tree(tree):
    for directory, _, files in os.walk(tree, followlinks=False):
        for name in files:
            path = pathlib.Path(directory) / name
            if path.is_symlink():
                continue
            if not stat.S_ISREG(path.lstat().st_mode):
                raise DeployError("Build artifact contains a special file")
            if sys.platform != "linux":
                with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as handle:
                    os.fsync(handle.fileno())
        if sys.platform != "linux":
            fsync_dir(directory)
    if sys.platform == "linux":
        # syncfs batches SD-card writes and flushes only this filesystem, not other mounts.
        try:
            subprocess.run(["/usr/bin/sync", "--file-system", str(tree)], check=True,
                           timeout=120, env=BASE_ENV, capture_output=True)
        except (OSError, subprocess.SubprocessError) as exc:
            raise DeployError("Cannot persist release filesystem") from exc


@dataclasses.dataclass
class Config:
    name: str
    repository: str
    repo_url: str
    service: str
    root: str
    state_dir: str
    env_file: str
    build_user: str
    test_command: list
    backup_hook: list
    branch: str = "main"
    requirements: list = dataclasses.field(default_factory=lambda: ["requirements.txt"])
    state_env: str = "STATE_DIR"
    test_env: dict = dataclasses.field(default_factory=dict)
    health_message: str = "healthy"
    health_failure: str = "listener failed"
    health_timeout: int = 1800
    command_timeout: int = 1800
    maintenance_lock: str = "/run/lock/pisobot-maintenance.lock"
    storage_marker: str = ""
    min_free_bytes: int = 1073741824

    @classmethod
    def load(cls, path):
        secure(path)
        try:
            config = cls(**json.loads(pathlib.Path(path).read_text()))
        except (TypeError, ValueError) as exc:
            raise DeployError("Invalid app configuration") from exc
        config.validate()
        return config

    def validate(self):
        if (not re.fullmatch(r"[a-z][a-z0-9-]*", self.name)
                or not re.fullmatch(r"[a-zA-Z0-9_.@-]+\.service", self.service)
                or not ci_gate.REPOSITORY.fullmatch(self.repository)):
            raise DeployError("Invalid app, repository or service name")
        if (not ci_gate.BRANCH.fullmatch(self.branch) or ".." in self.branch
                or self.branch.endswith((".", "/"))):
            raise DeployError("Invalid branch")
        for value in (self.root, self.state_dir, self.env_file, self.maintenance_lock):
            if (not isinstance(value, str) or not re.fullmatch(r"/[A-Za-z0-9_./-]+", value)
                    or ".." in pathlib.Path(value).parts):
                raise DeployError("Configuration paths must be absolute")
        root = pathlib.Path(self.root)
        if root.parent == pathlib.Path("/") or not self.root.startswith("/opt/"):
            raise DeployError("App root must be below /opt")
        if self.repo_url != f"https://github.com/{self.repository}.git":
            fixture = pathlib.Path("/opt/autodeploy-test")
            if (not root.is_relative_to(fixture) or root == fixture
                    or not self.service.startswith("autodeploy-fake-")
                    or not pathlib.Path(self.repo_url).is_relative_to(fixture)
                    or not pathlib.Path(self.state_dir).is_relative_to(fixture)
                    or not pathlib.Path(self.env_file).is_relative_to(fixture)
                    or not pathlib.Path(self.maintenance_lock).is_relative_to(fixture)):
                raise DeployError("Only public GitHub HTTPS repos (or fenced fake fixtures) are allowed")
        if pathlib.Path(self.state_dir).is_relative_to(root / "releases"):
            raise DeployError("State must be outside releases")
        for command in (self.test_command, self.backup_hook):
            if not isinstance(command, list) or not command or not all(isinstance(arg, str) for arg in command):
                raise DeployError("Commands must be nonempty argument arrays")
        if not self.backup_hook[0].startswith("/"):
            raise DeployError("Backup hook must be an installed absolute path")
        if pathlib.Path(self.backup_hook[0]).is_relative_to(root / "releases"):
            raise DeployError("Never execute a candidate backup hook as root")
        if (not isinstance(self.requirements, list)
                or not all(re.fullmatch(r"[A-Za-z0-9_.-]+\.txt", name) for name in self.requirements)):
            raise DeployError("Invalid requirements filenames")
        if not re.fullmatch(r"[A-Z][A-Z0-9_]*", self.state_env):
            raise DeployError("Invalid isolated state environment key")
        if (not isinstance(self.test_env, dict)
                or any(not re.fullmatch(r"[A-Z][A-Z0-9_]*", key) or not isinstance(value, str)
                       for key, value in self.test_env.items())
                or set(self.test_env) & (set(BASE_ENV) | {"HOME", "TMPDIR", self.state_env})):
            raise DeployError("Invalid isolated test environment")
        if not self.health_message or self.health_timeout < 3 or self.command_timeout < 1:
            raise DeployError("Invalid health or command timeout")


class Controller:
    def __init__(self, config):
        self.c = config
        self.root = pathlib.Path(config.root)
        self.cache = self.root / "cache.git"
        self.releases = self.root / "releases"
        self.venvs = self.root / "venvs"
        self.meta = self.root / "release-meta"
        self.logs = self.root / "deploy-logs"
        self.current = self.root / "current"
        self.runtime_venv = self.root / "runtime-venv"
        self.journal = self.root / "transaction.json"
        self.status = self.root / "deploy-state.json"
        self.build_session = self.root / "build-session.json"
        self.alerted = False

    def log(self, message):
        print(f"{self.c.name}: {message}", flush=True)

    def command(self, args, cwd=None, env=None, timeout=None, log=None):
        try:
            with contextlib.ExitStack() as stack:
                output = stack.enter_context(open(log, "a")) if log else subprocess.PIPE
                result = subprocess.run(
                    [str(arg) for arg in args], cwd=cwd, env=BASE_ENV | (env or {}),
                    timeout=timeout or self.c.command_timeout, check=True, text=True,
                    stdout=output, stderr=subprocess.STDOUT,
                )
            return result.stdout or ""
        except (OSError, subprocess.SubprocessError) as exc:
            raise DeployError(f"Command failed: {args[0]} ({type(exc).__name__})"
                              + (f"; see {log}" if log else "")) from exc

    def git(self, *args, timeout=None):
        return self.command(["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsync=all",
                             "-c", "core.fsmonitor=false", *args], timeout=timeout)

    def initialize(self):
        secure(self.root, directory=True)
        for directory in (self.releases, self.venvs, self.meta, self.logs, self.root / "scratch"):
            directory.mkdir(mode=0o755, exist_ok=True)
            secure(directory, directory=True)
        os.chmod(self.logs, 0o700)
        if not self.cache.exists():
            self.git("init", "--bare", self.cache)
            self.git("--git-dir", self.cache, "remote", "add", "origin", self.c.repo_url)
        secure(self.cache, directory=True)
        if self.git("--git-dir", self.cache, "remote", "get-url", "origin").strip() != self.c.repo_url:
            raise DeployError("Cache origin does not match configuration")
        secure(self.c.backup_hook[0])
        self.finish_build()

    @contextlib.contextmanager
    def lock(self):
        fd = os.open(self.c.maintenance_lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            info = os.fstat(fd)
            if info.st_uid != 0 or not stat.S_ISREG(info.st_mode) or info.st_mode & 0o022:
                raise DeployError("Maintenance lock is not root-controlled")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
        finally:
            os.close(fd)

    def release(self, sha):
        if not isinstance(sha, str) or not ci_gate.SHA.fullmatch(sha):
            raise DeployError("Invalid release SHA")
        path = self.releases / sha
        secure(path, directory=True)
        if self.git("-C", path, "rev-parse", "HEAD").strip() != sha:
            raise DeployError("Release HEAD mismatch")
        if (self.git("-C", path, "status", "--porcelain", "--untracked-files=all").strip()
                or (path / ".env").exists() or (path / ".env").is_symlink()):
            raise DeployError("Release is dirty or contains an environment file")
        return path

    def venv(self, value):
        path = pathlib.Path(value)
        if path != self.root / "venv":
            if path.parent != self.venvs or not ci_gate.SHA.fullmatch(path.name):
                raise DeployError("Invalid venv path")
        secure(path, directory=True)
        if not (path / "bin/python").is_file():
            raise DeployError("Venv Python is missing")
        return path

    def selected(self):
        if not self.current.is_symlink() or not self.runtime_venv.is_symlink():
            raise DeployError("Run the one-time migration before deployment")
        target = pathlib.Path(os.readlink(self.current))
        if target.parent != self.releases:
            raise DeployError("Current pointer is outside releases")
        return self.release(target.name), self.venv(os.readlink(self.runtime_venv))

    def head(self):
        result = self.git("ls-remote", "--heads", "--", self.c.repo_url,
                          "refs/heads/" + self.c.branch, timeout=20)
        fields = result.strip().split("\t")
        if (len(fields) != 2 or not ci_gate.SHA.fullmatch(fields[0])
                or fields[1] != "refs/heads/" + self.c.branch):
            raise ci_gate.GateError("Branch did not resolve to one SHA")
        return fields[0]

    def properties(self, service=None):
        result = self.command(["systemctl", "show", service or self.c.service,
                               "-p", "LoadState,ActiveState,MainPID,NRestarts,InvocationID,UnitFileState,User"])
        return dict(line.split("=", 1) for line in result.splitlines() if "=" in line)

    def preflight(self):
        state = pathlib.Path(self.c.state_dir)
        if not state.is_dir():
            raise DeployError("App state directory is missing")
        for name in (".import-in-progress", "HANDED-OFF-TO-PI"):
            if (state / name).exists() or (state / name).is_symlink():
                raise DeployError("App state is fenced or being imported")
        if self.c.storage_marker:
            secure(self.c.storage_marker)
            expected = pathlib.Path(self.c.storage_marker).read_text().strip()
            if expected != "root-disk":
                actual = self.command(["findmnt", "-rn", "-M", state, "-o", "UUID"]).strip()
                if not expected or actual != expected:
                    raise DeployError("Expected state storage is not mounted")
        if shutil.disk_usage(self.root).free < self.c.min_free_bytes:
            raise DeployError("Insufficient free release space")
        props = self.properties()
        if (props.get("ActiveState") != "active" or props.get("MainPID") in (None, "0")
                or props.get("UnitFileState") != "enabled"):
            raise DeployError("Watcher must already be active and enabled")
        builder = pwd.getpwnam(self.c.build_user)
        service_user = props.get("User") or "root"
        service_uid = (int(service_user) if service_user.isdigit()
                       else pwd.getpwnam(service_user).pw_uid)
        if builder.pw_uid == 0 or service_uid == 0 or builder.pw_uid == service_uid:
            raise DeployError("Use a separate unprivileged build account")

    def stop(self):
        self.command(["systemctl", "stop", self.c.service], timeout=240)
        props = self.properties()
        if props.get("ActiveState") not in ("inactive", "failed") or props.get("MainPID") != "0":
            raise DeployError("Service did not stop; no pointers will be changed")

    def start_health(self):
        since = int(time.time())
        self.command(["systemctl", "start", self.c.service], timeout=60)
        baseline = self.properties()
        pid, invocation = baseline.get("MainPID"), baseline.get("InvocationID")
        if (baseline.get("ActiveState") != "active" or not pid or pid == "0"
                or not invocation or baseline.get("NRestarts") != "0"):
            raise DeployError("Service did not start cleanly")
        deadline, healthy_since = time.monotonic() + self.c.health_timeout, None
        while time.monotonic() < deadline:
            props = self.properties()
            if (props.get("ActiveState") != "active" or props.get("MainPID") != pid
                    or props.get("InvocationID") != invocation or props.get("NRestarts") != "0"):
                raise DeployError("Service exited or restarted during health check")
            output = self.command([
                "journalctl", "--no-pager", "--output=json", "--unit", self.c.service,
                f"--since=@{since}", f"_SYSTEMD_INVOCATION_ID={invocation}", f"_PID={pid}",
            ], timeout=20)
            try:
                messages = [json.loads(line).get("MESSAGE", "") for line in output.splitlines()]
            except ValueError as exc:
                raise DeployError("Cannot parse health journal") from exc
            if any(self.c.health_failure and self.c.health_failure in message
                   for message in messages if isinstance(message, str)):
                raise DeployError("Service listener reported failure")
            if any(self.c.health_message in message for message in messages if isinstance(message, str)):
                healthy_since = healthy_since or time.monotonic()
                if time.monotonic() - healthy_since >= 2:
                    return
            time.sleep(1)
        raise DeployError("No fresh healthy cycle before timeout (portal outages can cause this)")

    def sandbox(self, command, source, venv, sha, network=False):
        builder = pwd.getpwnam(self.c.build_user)
        scratch = pathlib.Path(tempfile.mkdtemp(dir=self.root / "scratch"))
        unit = f"{self.c.name}-build-{uuid.uuid4().hex}.service"
        if network and (venv.parent != self.venvs or not ci_gate.SHA.fullmatch(venv.name)):
            raise DeployError("Only a new permanent venv may be build-writable")
        save_json(self.build_session, {
            "unit": unit, "scratch": str(scratch), "venv": str(venv) if network else None,
        })
        try:
            if network:
                set_owner(venv, builder.pw_uid, builder.pw_gid)
            shutil.copytree(source, scratch / "source", symlinks=True)
            for name in ("home", "state", "tmp"):
                (scratch / name).mkdir()
            set_owner(scratch, builder.pw_uid, builder.pw_gid)
            os.chmod(scratch, 0o700)
            environment = BASE_ENV | self.c.test_env | {
                "HOME": str(scratch / "home"), "TMPDIR": str(scratch / "tmp"),
                self.c.state_env: str(scratch / "state"),
            }
            options = [
                f"User={self.c.build_user}", f"Group={builder.pw_gid}",
                f"WorkingDirectory={scratch / 'source'}", "NoNewPrivileges=yes",
                "ProtectSystem=strict", "ProtectHome=yes", "PrivateTmp=yes",
                "PrivateDevices=yes", "ProtectKernelTunables=yes", "ProtectControlGroups=yes",
                "RestrictSUIDSGID=yes", "KillMode=control-group", "TasksMax=128",
                "MemoryMax=1200M", f"RuntimeMaxSec={self.c.command_timeout}",
                f"ReadWritePaths={scratch}" + (f" {venv}" if network else ""),
                f"InaccessiblePaths=-{self.c.state_dir} -{self.c.env_file}",
            ]
            if not network:
                options.append("PrivateNetwork=yes")
            args = ["systemd-run", "--quiet", "--wait", "--pipe", "--collect",
                    "--service-type=exec", f"--unit={unit}"]
            for option in options:
                args.extend(["--property", option])
            args.extend(["/usr/bin/env", "-i", *[f"{key}={value}" for key, value in environment.items()]])
            args.extend(str(arg).replace("{source}", str(scratch / "source")) for arg in command)
            self.command(args, timeout=self.c.command_timeout + 30, log=self.logs / f"{sha}.log")
        finally:
            self.finish_build()

    def finish_build(self):
        if not self.build_session.exists() and not self.build_session.is_symlink():
            return
        data = read_json(self.build_session)
        unit, scratch = data["unit"], pathlib.Path(data["scratch"])
        if (not re.fullmatch(re.escape(self.c.name) + r"-build-[0-9a-f]{32}\.service", unit)
                or scratch.parent != self.root / "scratch" or not scratch.name.startswith("tmp")):
            raise DeployError("Invalid interrupted build record")
        props = self.properties(unit)
        if props.get("LoadState") != "not-found":
            self.command(["systemctl", "stop", unit], timeout=60)
            props = self.properties(unit)
            if (props.get("LoadState") != "not-found"
                    and (props.get("MainPID") != "0"
                         or props.get("ActiveState") not in ("inactive", "failed"))):
                raise DeployError("Build process did not stop; refusing artifact promotion")
        if data["venv"]:
            venv = pathlib.Path(data["venv"])
            if venv.parent != self.venvs or not ci_gate.SHA.fullmatch(venv.name) or venv.is_symlink():
                raise DeployError("Invalid interrupted venv")
            if venv.exists():
                set_owner(venv, 0, 0)
        if scratch.is_symlink():
            raise DeployError("Interrupted scratch root is a symlink")
        if scratch.exists():
            shutil.rmtree(scratch)
        self.build_session.unlink()
        fsync_dir(self.root)

    def requirements_equal(self, left, right):
        for name in self.c.requirements:
            a, b = left / name, right / name
            if not a.is_file() or not b.is_file() or a.read_bytes() != b.read_bytes():
                return False
        return True

    def prepare(self, sha, previous, previous_venv):
        self.git("--git-dir", self.cache, "fetch", "--no-tags", "origin", "refs/heads/" + self.c.branch)
        self.git("--git-dir", self.cache, "merge-base", "--is-ancestor", previous.name, sha)
        self.git("--git-dir", self.cache, "merge-base", "--is-ancestor", sha, "FETCH_HEAD")
        target = self.releases / sha
        if not target.exists():
            self.git("--git-dir", self.cache, "worktree", "add", "--detach", target, sha)
            fsync_dir(self.releases)
        target = self.release(sha)
        if self.requirements_equal(previous, target):
            venv = previous_venv
        else:
            venv = self.venvs / sha
            if venv.exists():
                # An interrupted build is never treated as a verified environment.
                secure(venv, directory=True)
                shutil.rmtree(venv)
            builder = pwd.getpwnam(self.c.build_user)
            venv.mkdir(mode=0o755)
            self.log(f"BUILD {sha}; permanent unprivileged venv")
            self.sandbox(
                ["/bin/bash", "-euc", BUILD_VENV, "autodeploy-build", str(venv),
                 *["{source}/" + name for name in self.c.requirements]],
                target, venv, sha, network=True)
            sync_tree(venv)
            fsync_dir(self.venvs)
        self.sandbox([arg.replace("{python}", str(venv / "bin/python")) for arg in self.c.test_command],
                     target, venv, sha)
        self.log(f"TESTED {sha}; isolated suite passed")
        sync_tree(target)
        save_json(self.meta / f"{sha}.json", {"venv": str(venv), "staged_at": time.time()})
        return target, venv

    def checkpoint(self, transaction, phase):
        transaction["phase"] = phase
        save_json(self.journal, transaction)

    def clear_journal(self):
        self.journal.unlink()
        fsync_dir(self.root)

    def record_failure(self, sha):
        value = read_json(self.status)
        value["failed_sha"] = sha
        save_json(self.status, value)

    def restore(self, transaction, boot=False):
        if boot:
            props = self.properties()
            if props.get("MainPID") != "0" or props.get("ActiveState") not in ("inactive", "failed"):
                raise DeployError("Boot recovery requires an inactive watcher")
        else:
            self.stop()
        previous = self.release(transaction["previous"])
        venv = self.venv(transaction["previous_venv"])
        self.checkpoint(transaction, "rolling-back")
        switch(self.current, previous)
        switch(self.runtime_venv, venv)
        self.record_failure(transaction["candidate"])
        if not boot:
            if self.properties().get("UnitFileState") != "enabled":
                raise DeployError("Watcher was disabled; left stopped with recovery journal")
            try:
                self.start_health()
            except DeployError:
                self.stop()
                raise
        self.clear_journal()
        self.log(f"ROLLBACK {transaction['candidate']} -> {previous.name}"
                 + ("; boot startup will health-check operationally" if boot else "; healthy"))

    def recover(self, boot=False):
        if not self.journal.exists() and not self.journal.is_symlink():
            return
        transaction = read_json(self.journal)
        if set(transaction) != {"previous", "previous_venv", "candidate", "phase"}:
            raise DeployError("Malformed deployment journal; refusing startup")
        if not ci_gate.SHA.fullmatch(transaction["candidate"]):
            raise DeployError("Invalid journal candidate")
        self.restore(transaction, boot=boot)
        self.alert(f"Recovered interrupted deployment {transaction['candidate'][:12]}; reverted")

    def transaction(self, target, venv):
        previous, previous_venv = self.selected()
        data = {"previous": previous.name, "previous_venv": str(previous_venv),
                "candidate": target.name, "phase": "prepared"}
        self.checkpoint(data, "prepared")
        try:
            self.stop()
            self.checkpoint(data, "stopped")
            self.command(self.c.backup_hook, env={
                "AUTODEPLOY_CURRENT": str(previous), "AUTODEPLOY_VENV": str(previous_venv),
                "AUTODEPLOY_SHA": target.name,
                "AUTODEPLOY_STATE_DIR": self.c.state_dir, "AUTODEPLOY_ENV_FILE": self.c.env_file,
            }, log=self.logs / f"{target.name}-backup.log")
            self.checkpoint(data, "switching")
            switch(self.current, target)
            switch(self.runtime_venv, venv)
            self.checkpoint(data, "selected")
            self.start_health()
            metadata = read_json(self.meta / f"{target.name}.json")
            metadata["deployed_at"] = time.time()
            save_json(self.meta / f"{target.name}.json", metadata)
            self.clear_journal()
        except (DeployError, OSError):
            self.restore(data)
            raise
        self.log(f"DEPLOYED {target.name}; fresh stable healthy cycle")
        self.alert(f"Deployed {target.name[:12]}; healthy")
        return previous.name

    def alert(self, message):
        self.alerted = True
        message = f"{self.c.name}: {message}"
        data = read_json(self.status)
        data["pending_alert"] = message
        save_json(self.status, data)
        self.send_alert(message)

    def send_alert(self, message):
        # Never log HTTP exceptions: their text can contain the token-bearing URL.
        try:
            secure(self.c.env_file)
            if pathlib.Path(self.c.env_file).stat().st_mode & 0o077:
                raise DeployError("Alert environment must be root-private")
            import shlex
            values = {}
            for line in pathlib.Path(self.c.env_file).read_text().splitlines():
                if not line.strip() or line.lstrip().startswith("#"):
                    continue
                key, separator, value = line.partition("=")
                if separator and key.strip() in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"):
                    parsed = shlex.split(value, comments=True)
                    values[key.strip()] = " ".join(parsed)
            token, chat = values.get("TELEGRAM_BOT_TOKEN"), values.get("TELEGRAM_CHAT_ID")
            if not token or not chat:
                raise DeployError("Alert credentials are missing")
            body = urllib.parse.urlencode({"chat_id": chat, "text": message}).encode()
            request = urllib.request.Request(
                f"https://api.telegram.org/bot{token}/sendMessage", data=body, method="POST")
            with urllib.request.urlopen(request, timeout=15) as response:
                result = json.load(response)
            if not isinstance(result, dict) or result.get("ok") is not True:
                raise DeployError("Telegram rejected alert")
        except (DeployError, OSError, ValueError, urllib.error.URLError) as exc:
            self.log(f"ERROR alert delivery failed ({type(exc).__name__}); queued for retry")
            return
        data = read_json(self.status)
        data.pop("pending_alert", None)
        save_json(self.status, data)

    def prune(self, previous):
        candidates = [path for path in self.releases.iterdir()
                      if path.is_dir() and not path.is_symlink() and ci_gate.SHA.fullmatch(path.name)]
        candidates.sort(
            key=lambda path: read_json(self.meta / f"{path.name}.json").get("deployed_at", 0),
            reverse=True)
        keep = {self.selected()[0].name, previous}
        for path in candidates:
            if len(keep) < 3:
                keep.add(path.name)
        for path in candidates:
            if path.name not in keep:
                self.release(path.name)
                self.git("--git-dir", self.cache, "worktree", "remove", path)
                (self.meta / f"{path.name}.json").unlink(missing_ok=True)
        used = {read_json(path)["venv"] for path in self.meta.glob("*.json")}
        for path in self.venvs.iterdir():
            if (path.is_dir() and not path.is_symlink() and ci_gate.SHA.fullmatch(path.name)
                    and str(path) not in used):
                secure(path, directory=True)
                shutil.rmtree(path)

    def migrate(self, source, original_venv, approved):
        source, original_venv = pathlib.Path(source), pathlib.Path(original_venv)
        secure(source, directory=True)
        if original_venv != self.root / "venv":
            raise DeployError("Keep the original venv at its existing absolute path")
        self.venv(str(original_venv))
        if (not ci_gate.SHA.fullmatch(approved)
                or self.git("-c", f"safe.directory={source}", "-C", source,
                            "rev-parse", "HEAD").strip() != approved
                or self.git("-c", f"safe.directory={source}", "-C", source,
                            "status", "--porcelain", "--untracked-files=all").strip()
                or (source / ".env").exists() or (source / ".env").is_symlink()):
            raise DeployError("Source must be the approved, clean checkout without .env")
        target = self.releases / approved
        if not target.exists():
            self.git("--git-dir", self.cache, "fetch", "--no-tags", source, approved)
            self.git("--git-dir", self.cache, "worktree", "add", "--detach", target, approved)
        self.release(approved)
        sync_tree(target)
        for link, value in ((self.current, target), (self.runtime_venv, original_venv)):
            if link.exists() or link.is_symlink():
                if not link.is_symlink() or pathlib.Path(os.readlink(link)) != value:
                    raise DeployError("Migration would replace an existing unexpected pointer")
            else:
                switch(link, value)
        save_json(self.meta / f"{approved}.json", {
            "venv": str(original_venv), "staged_at": time.time(), "deployed_at": time.time(),
        })
        self.log(f"MIGRATED pointers to {approved}; original checkout/venv untouched; service not restarted")

    def run(self):
        self.recover()
        data = read_json(self.status)
        if data.get("pending_alert"):
            self.send_alert(data["pending_alert"])
            data = read_json(self.status)
        self.preflight()
        previous, previous_venv = self.selected()
        if data.get("wait_until", 0) > time.time():
            self.log("WAIT GitHub API backoff")
            return
        sha = self.head()
        if sha == previous.name or sha == data.get("failed_sha"):
            self.log(f"SKIP {sha}; already selected or previously failed")
            return
        try:
            if not ci_gate.passed(self.c.repository, self.c.branch, sha):
                self.log(f"WAIT {sha}; no qualifying successful push CI")
                return
        except ci_gate.GateError as exc:
            data["wait_until"] = time.time() + getattr(exc, "retry_after", 300)
            save_json(self.status, data)
            self.log(f"WAIT {sha}; GitHub API unavailable, backing off")
            return
        try:
            target, venv = self.prepare(sha, previous, previous_venv)
            if self.head() != sha:
                self.log(f"WAIT {sha}; newer main superseded staged candidate")
                return
            self.preflight()
            previous_sha = self.transaction(target, venv)
        except (DeployError, OSError) as exc:
            self.record_failure(sha)
            self.alert(f"Deployment {sha[:12]} failed; "
                       + ("recovery journal remains; intervene" if self.journal.exists()
                          else "previous release retained"))
            raise DeployError(str(exc) if isinstance(exc, DeployError) else type(exc).__name__) from exc
        try:
            self.prune(previous_sha)
        except (DeployError, OSError, KeyError) as exc:
            self.alert(f"Deployment {sha[:12]} healthy, but release retention failed; intervene")
            raise DeployError("Release retention failed; healthy deployment retained") from exc


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    commands = parser.add_subparsers(dest="mode", required=True)
    commands.add_parser("run")
    commands.add_parser("verify")
    recovery = commands.add_parser("recover")
    recovery.add_argument("--boot", action="store_true")
    migration = commands.add_parser("migrate")
    migration.add_argument("--source", required=True)
    migration.add_argument("--venv", required=True)
    migration.add_argument("--approved-sha", required=True)
    rollback = commands.add_parser("rollback")
    rollback.add_argument("sha")
    commands.add_parser("retry")
    args = parser.parse_args(argv)
    if os.geteuid() != 0 or sys.platform != "linux":
        parser.error("Controller requires Linux root; use only reviewed, installed copies")
    os.umask(0o022)
    controller = None
    try:
        controller = Controller(Config.load(args.config))
        with controller.lock():
            controller.initialize()
            if args.mode == "migrate":
                controller.migrate(args.source, args.venv, args.approved_sha)
            elif args.mode == "recover":
                controller.recover(boot=args.boot)
                controller.selected()
            elif args.mode == "retry":
                data = read_json(controller.status)
                data.pop("failed_sha", None)
                data.pop("wait_until", None)
                save_json(controller.status, data)
                controller.log("Owner retry authorized")
            elif args.mode == "verify":
                controller.preflight()
                target, venv = controller.selected()
                controller.sandbox(
                    [arg.replace("{python}", str(venv / "bin/python")) for arg in controller.c.test_command],
                    target, venv, target.name)
                controller.log(f"VERIFIED {target.name}; isolated suite passed")
            elif args.mode == "rollback":
                controller.recover()
                controller.preflight()
                target = controller.release(args.sha)
                venv = controller.venv(read_json(controller.meta / f"{args.sha}.json")["venv"])
                controller.record_failure(controller.selected()[0].name)
                previous_sha = controller.transaction(target, venv)
                controller.prune(previous_sha)
            else:
                controller.run()
        if args.mode == "run" and read_json(controller.status).get("pending_alert"):
            return 1
        return 0
    except BlockingIOError:
        if args.mode == "run":
            print("WAIT maintenance lock held", flush=True)
            return 0
        print("ERROR maintenance lock held; recovery/startup refused", file=sys.stderr)
    except (DeployError, ci_gate.GateError, OSError, KeyError, TypeError, ValueError) as exc:
        # Never include arbitrary exception text: env/HTTP errors can contain secrets.
        print(f"ERROR {str(exc) if isinstance(exc, DeployError) else type(exc).__name__}", file=sys.stderr)
        if controller and args.mode in ("run", "recover", "rollback") and not controller.alerted:
            try:
                controller.alert("Controller/recovery failed; inspect service and journal; intervene")
            except (DeployError, OSError, ValueError, KeyError):
                print("ERROR unable to queue owner alert", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
