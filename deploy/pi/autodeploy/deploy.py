#!/usr/bin/env python3
"""Root-installed, pull-based deployment controller. Candidate code never runs as root."""

import argparse
import contextlib
import dataclasses
import fcntl
import hashlib
import http.client
import json
import os
import pathlib
import pwd
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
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
umask 022
/usr/bin/python3 -m venv "$1"
venv="$1"
shift
options=(--no-input)
while (( $# )) && [[ "$1" != "--" && "$1" == -* ]]; do
    options+=("$1")
    shift
done
if [[ "${1:-}" == "--" ]]; then
    shift
fi
requirements=()
for filename in "$@"; do requirements+=(-r "$filename"); done
if (( ${#requirements[@]} )); then
    "$venv/bin/python" -m pip install "${options[@]}" "${requirements[@]}"
fi
"$venv/bin/python" -m pip check
'''
# Per-release app venv layered on a shared, immutable dependency venv via a .pth file.
APP_INSTALL = '''
umask 022
app="$1" deps="$2" source="$3"
/usr/bin/python3 -m venv --without-pip "$app"
purelib() { "$1/bin/python" -c 'import sysconfig; print(sysconfig.get_path("purelib"))'; }
printf '%s\\n' "$(purelib "$deps")" > "$(purelib "$app")/_autodeploy_deps.pth"
"$app/bin/python" -m pip install --no-input --no-index --no-deps --force-reinstall \\
    --no-build-isolation "$source"
"$app/bin/python" -m pip check
'''
SAFE_PATH = re.compile(r"/[A-Za-z0-9_./-]+\Z")
FILENAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*\Z")
PINNED_REQ = re.compile(r"([A-Za-z0-9][A-Za-z0-9_.-]*)(\[[A-Za-z0-9_,.-]+\])?==[A-Za-z0-9_.!+-]+\Z")
PKG_HEAD = re.compile(r"([A-Za-z0-9][A-Za-z0-9_.-]*)")
SHA256_HASH = re.compile(r"--hash=sha256:[0-9a-f]{64}\Z")
ANY_HASH = re.compile(r"--hash=[A-Za-z0-9_]+:[0-9a-fA-F]+\Z")
ENV_KEY = re.compile(r"[A-Z][A-Z0-9_]*\Z")
UNIT = re.compile(r"[a-zA-Z0-9_.@-]+\.service\Z")
DEPS = re.compile(r"deps-[0-9a-f]{64}\Z")
FIXTURE = pathlib.Path("/opt/autodeploy-test")
DEPS_PTH = "_autodeploy_deps.pth"
COMPLETE = ".autodeploy-complete"
LOG_HEAD_BYTES = 256 * 1024
LOG_TAIL_BYTES = 1024 * 1024
SUMMARY_LINES = 20
SUMMARY = re.compile(
    r"(?:FAIL|ERROR): |Ran \d+ tests? in |OK\b|FAILED\b|ERROR\b|E +\S|"
    r"=+ .*\b(?:passed|failed|errors?)\b|\d+ (?:passed|failed|errors?)\b|"
    r"\w+(?:Error|Exception): |Traceback|subprocess-exited")
MISSING = object()


class DeployError(Exception):
    pass


def safe_path(value):
    return (isinstance(value, str) and SAFE_PATH.fullmatch(value) is not None
            and ".." not in pathlib.Path(value).parts)


def normalize_pkg(spec):
    match = PKG_HEAD.match(spec.strip())
    if not match:
        raise DeployError(f"Invalid requirement specifier: {spec!r}")
    return re.sub(r"[-_.]+", "-", match.group(1)).lower()


def summarize(text):
    """Bounded failure digest: matching result lines, else the last lines, each truncated."""
    lines = [line.rstrip() for line in text.splitlines() if line.strip()]
    picked = [line for line in lines if SUMMARY.match(line.lstrip())]
    if not picked:
        picked = lines[-10:]
    if len(picked) > SUMMARY_LINES:
        picked = picked[:SUMMARY_LINES - 6] + ["..."] + picked[-5:]
    return [line if len(line) <= 200 else line[:197] + "..." for line in picked]


class BoundedLog:
    """Keep the first and last bytes of a command's output so logs stay bounded and useful."""

    def __init__(self, handle):
        self.handle, self.written, self.omitted, self.tail = handle, 0, 0, bytearray()

    def pump(self, stream):
        for chunk in iter(lambda: stream.read(65536), b""):
            room = max(0, LOG_HEAD_BYTES - self.written)
            if room:
                self.handle.write(chunk[:room])
                self.written += min(room, len(chunk))
                chunk = chunk[room:]
            self.tail += chunk
            if len(self.tail) > LOG_TAIL_BYTES:
                self.omitted += len(self.tail) - LOG_TAIL_BYTES
                del self.tail[:len(self.tail) - LOG_TAIL_BYTES]

    def finish(self):
        if self.omitted:
            self.handle.write(f"\n[... {self.omitted} bytes omitted ...]\n".encode())
        self.handle.write(self.tail)
        self.handle.flush()

    def text(self):
        if self.omitted or self.written >= LOG_HEAD_BYTES:
            return bytes(self.tail).decode(errors="replace")
        self.handle.flush()
        return pathlib.Path(self.handle.name).read_bytes().decode(errors="replace")


def read_env_keys(path, keys):
    """Parse only the named keys from a root-private KEY=value file; never return other values."""
    secure(path)
    if pathlib.Path(path).stat().st_mode & 0o077:
        raise DeployError("Secret environment file must be root-private (0600)")
    values = {}
    for line in pathlib.Path(path).read_text().splitlines():
        key, separator, value = line.strip().removeprefix("export ").partition("=")
        if separator and key.strip() in keys:
            values[key.strip()] = " ".join(shlex.split(value, comments=True))
    return values


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


# No proxies (environment proxies would see the bearer token) and no redirects.
HTTP_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())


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
    backup_hook: list = None
    branch: str = "main"
    ci_gate: bool = True
    ci_workflow: str = "tests.yml"
    ci_job: str = "unittest"
    git_ssh_key: str = ""
    git_known_hosts: str = "/etc/autodeploy/known_hosts"
    install_mode: str = "requirements"
    requirements: list = dataclasses.field(default_factory=lambda: ["requirements.txt"])
    lock_file: str = "requirements.lock"
    lock_files: list = dataclasses.field(default_factory=list)
    require_hashes: bool = None
    only_binary: bool = False
    pyproject_extras: list = dataclasses.field(default_factory=list)
    app_install: bool = False
    python_min: str = ""
    state_env: str = "STATE_DIR"
    test_env: dict = dataclasses.field(default_factory=dict)
    health_type: str = "journal"
    health_message: str = "healthy"
    health_failure: str = "listener failed"
    health_url: str = ""
    health_token_file: str = ""
    health_token_key: str = ""
    health_expect: dict = dataclasses.field(default_factory=dict)
    health_stable_seconds: int = 2
    health_timeout: int = 1800
    command_timeout: int = 1800
    test_timeout: int = 0
    build_timeout: int = 0
    restart_after: list = dataclasses.field(default_factory=list)
    alert_env_file: str = ""
    alert_token_key: str = "TELEGRAM_BOT_TOKEN"
    alert_chat_key: str = "TELEGRAM_CHAT_ID"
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

    def locks(self):
        return list(self.lock_files) if self.lock_files else [self.lock_file]

    def fixture(self):
        """Rehearsal fixtures may use local repos, but only fully fenced below /opt/autodeploy-test."""
        root = pathlib.Path(self.root)
        return (root.is_relative_to(FIXTURE) and root != FIXTURE
                and self.service.startswith("autodeploy-fake-")
                and all(pathlib.Path(value).is_relative_to(FIXTURE)
                        for value in (self.state_dir, self.env_file, self.maintenance_lock)))

    def validate(self):
        if (not re.fullmatch(r"[a-z][a-z0-9-]*", self.name)
                or not isinstance(self.service, str) or not UNIT.fullmatch(self.service)
                or not isinstance(self.repository, str) or not ci_gate.REPOSITORY.fullmatch(self.repository)):
            raise DeployError("Invalid app, repository or service name")
        if (not ci_gate.BRANCH.fullmatch(self.branch) or ".." in self.branch
                or self.branch.endswith((".", "/"))):
            raise DeployError("Invalid branch")
        for value in (self.root, self.state_dir, self.env_file, self.maintenance_lock):
            if not safe_path(value):
                raise DeployError("Configuration paths must be absolute")
        root = pathlib.Path(self.root)
        if root.parent == pathlib.Path("/") or not self.root.startswith("/opt/"):
            raise DeployError("App root must be below /opt")
        fixture = self.fixture()
        if not isinstance(self.repo_url, str) or not isinstance(self.git_ssh_key, str):
            raise DeployError("Invalid repository URL")
        if self.git_ssh_key:
            allowed = self.repo_url in (f"git@github.com:{self.repository}.git",
                                        f"ssh://git@github.com/{self.repository}.git")
            local = re.fullmatch(r"ssh://[a-z_][a-z0-9_-]*@localhost(?::\d{1,5})?(/[A-Za-z0-9_./-]+)", self.repo_url)
            if not allowed and not (fixture and local and safe_path(local[1])
                                    and pathlib.Path(local[1]).is_relative_to(FIXTURE)):
                raise DeployError("SSH deploy keys are only for GitHub SSH URLs (or fenced fixtures)")
            for value in (self.git_ssh_key, self.git_known_hosts):
                if not safe_path(value) or not (pathlib.Path(value).is_relative_to("/etc/autodeploy")
                                                or (fixture and pathlib.Path(value).is_relative_to(FIXTURE))):
                    raise DeployError("Deploy key and known_hosts must be root-owned under /etc/autodeploy")
        elif self.repo_url != f"https://github.com/{self.repository}.git":
            if not fixture or not safe_path(self.repo_url) or not pathlib.Path(self.repo_url).is_relative_to(FIXTURE):
                raise DeployError("Only GitHub HTTPS/SSH repos (or fenced fake fixtures) are allowed")
        if (not isinstance(self.ci_gate, bool)
                or not re.fullmatch(r"[A-Za-z0-9_.-]+\.ya?ml", str(self.ci_workflow))
                or not re.fullmatch(r"[A-Za-z0-9 _.()/-]+", str(self.ci_job))):
            raise DeployError("Invalid CI gate settings")
        if pathlib.Path(self.state_dir).is_relative_to(root / "releases"):
            raise DeployError("State must be outside releases")
        if self.backup_hook in (None, []):
            self.backup_hook = []
        elif (not isinstance(self.backup_hook, list)
              or not all(isinstance(arg, str) and arg for arg in self.backup_hook)
              or not self.backup_hook[0].startswith("/")):
            raise DeployError("Backup hook must be null or an installed absolute argument array")
        elif any(pathlib.Path(self.backup_hook[0]).is_relative_to(root / name)
                 for name in ("releases", "current", "venvs", "runtime-venv", "scratch", "cache.git")):
            raise DeployError("Never execute candidate code as root")
        if (not isinstance(self.test_command, list) or not self.test_command
                or not all(isinstance(arg, str) for arg in self.test_command)):
            raise DeployError("Commands must be nonempty argument arrays")
        if (self.install_mode not in ("requirements", "lock", "lock-or-pyproject")
                or not isinstance(self.app_install, bool)
                or (self.install_mode == "lock-or-pyproject" and not self.app_install)):
            raise DeployError("Invalid install mode (lock-or-pyproject requires app_install)")
        if self.require_hashes is None:
            self.require_hashes = self.install_mode == "lock"
        if not isinstance(self.require_hashes, bool) or not isinstance(self.only_binary, bool):
            raise DeployError("Invalid dependency verification settings")
        if self.require_hashes and self.install_mode != "lock":
            raise DeployError("require_hashes requires install_mode 'lock'")
        if (not isinstance(self.requirements, list)
                or (self.install_mode == "requirements" and not self.requirements)
                or not all(isinstance(name, str) and FILENAME.fullmatch(name) and name.endswith(".txt")
                           for name in self.requirements)
                or not isinstance(self.lock_file, str) or not FILENAME.fullmatch(self.lock_file)
                or not isinstance(self.lock_files, list)
                or not all(isinstance(name, str) and FILENAME.fullmatch(name) for name in self.lock_files)
                or len(set(self.lock_files)) != len(self.lock_files)
                or not isinstance(self.pyproject_extras, list)
                or not all(isinstance(name, str) and FILENAME.fullmatch(name)
                           for name in self.pyproject_extras)):
            raise DeployError("Invalid requirements filenames")
        if not re.fullmatch(r"(\d+\.\d+)?", str(self.python_min)):
            raise DeployError("Invalid minimum Python version")
        if not ENV_KEY.fullmatch(self.state_env):
            raise DeployError("Invalid isolated state environment key")
        if (not isinstance(self.test_env, dict)
                or any(not ENV_KEY.fullmatch(key) or not isinstance(value, str)
                       for key, value in self.test_env.items())
                or set(self.test_env) & (set(BASE_ENV) | {"HOME", "TMPDIR", self.state_env})):
            raise DeployError("Invalid isolated test environment")
        if self.health_type == "journal":
            if not self.health_message:
                raise DeployError("Journal health needs a health message")
        elif self.health_type == "http":
            if not re.fullmatch(r"http://(127\.0\.0\.1|\[::1\]|localhost)(:\d{1,5})?/[A-Za-z0-9_./?=&-]*",
                                str(self.health_url)):
                raise DeployError("HTTP health must be a loopback http:// URL")
            if bool(self.health_token_file) != bool(self.health_token_key) or (
                    self.health_token_file and (not safe_path(self.health_token_file)
                                                or not ENV_KEY.fullmatch(self.health_token_key))):
                raise DeployError("Health token needs both a root-private file and one key")
            if not isinstance(self.health_expect, dict) or not all(
                    isinstance(key, str) and (value is None or isinstance(value, (bool, int, str)))
                    for key, value in self.health_expect.items()):
                raise DeployError("Health expectations must map keys to JSON scalars")
        else:
            raise DeployError("Health type must be journal or http")
        for value in (self.health_stable_seconds, self.health_timeout, self.command_timeout,
                      self.test_timeout, self.build_timeout):
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise DeployError("Timeouts must be non-negative integers")
        if self.health_timeout < 3 or self.command_timeout < 1 or self.health_stable_seconds >= self.health_timeout:
            raise DeployError("Invalid health or command timeout")
        if (not isinstance(self.restart_after, list)
                or not all(isinstance(unit, str) and UNIT.fullmatch(unit) and unit != self.service
                           for unit in self.restart_after)):
            raise DeployError("restart_after must list other .service units")
        if ((self.alert_env_file and not safe_path(self.alert_env_file))
                or not ENV_KEY.fullmatch(str(self.alert_token_key))
                or not ENV_KEY.fullmatch(str(self.alert_chat_key))):
            raise DeployError("Invalid alert settings")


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

    def command(self, args, cwd=None, env=None, timeout=None, log=None, label=None):
        timeout = timeout or self.c.command_timeout
        args = [str(arg) for arg in args]
        label = label or args[0]
        if log:
            return self.logged(args, cwd, BASE_ENV | (env or {}), timeout, log, label)
        try:
            result = subprocess.run(
                args, cwd=cwd, env=BASE_ENV | (env or {}), timeout=timeout, check=True, text=True,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            )
            return result.stdout or ""
        except subprocess.TimeoutExpired as exc:
            raise DeployError(f"{label} timed out after {timeout} s") from exc
        except (OSError, subprocess.SubprocessError) as exc:
            raise DeployError(f"Command failed: {label} ({type(exc).__name__})") from exc

    def logged(self, args, cwd, env, timeout, log, label):
        """Run with a truncated-per-run, size-bounded log that ends in a filtered summary."""
        started, timed_out, code = time.monotonic(), False, None
        with open(log, "wb") as handle:
            writer = BoundedLog(handle)
            try:
                process = subprocess.Popen(args, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            except OSError as exc:
                raise DeployError(f"Command failed: {label} ({type(exc).__name__})") from exc
            reader = threading.Thread(target=writer.pump, args=(process.stdout,), daemon=True)
            reader.start()
            try:
                code = process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                process.kill()
                process.wait()
            reader.join(30)
            if not reader.is_alive():
                process.stdout.close()
            elapsed = time.monotonic() - started
            # A sandbox stopped by RuntimeMaxSec exits non-zero just before our own deadline.
            timed_out = timed_out or (code != 0 and elapsed >= timeout - 35)
            writer.finish()
            summary = summarize(writer.text())
            outcome = (f"timed out after {timeout} s" if timed_out
                       else "succeeded" if code == 0 else f"failed (exit {code})")
            handle.write((f"\n==== AUTODEPLOY {label} {outcome} in {elapsed:.0f} s ====\n"
                          + "\n".join(summary) + "\n").encode())
        if code != 0 or timed_out:
            raise DeployError(f"{label} {outcome}; log {log}\n" + "\n".join(summary))
        return ""

    def git_env(self):
        protocols = "file:ssh" if self.c.git_ssh_key else "file:https"
        env = {"GIT_ALLOW_PROTOCOL": protocols}
        if self.c.git_ssh_key:
            # Paths are validated to a shell-safe character set; the key itself is never read here.
            env["GIT_SSH_COMMAND"] = (
                f"/usr/bin/ssh -F /dev/null -i {self.c.git_ssh_key} -o IdentitiesOnly=yes "
                f"-o IdentityAgent=none -o UserKnownHostsFile={self.c.git_known_hosts} "
                "-o GlobalKnownHostsFile=/dev/null -o StrictHostKeyChecking=yes -o BatchMode=yes "
                "-o ConnectTimeout=20 -o LogLevel=ERROR")
        return env

    def git(self, *args, timeout=None):
        return self.command(["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsync=all",
                             "-c", "core.fsmonitor=false", *args], timeout=timeout, env=self.git_env())

    def initialize(self):
        secure(self.root, directory=True)
        for directory in (self.releases, self.venvs, self.meta, self.logs, self.root / "scratch"):
            directory.mkdir(mode=0o755, exist_ok=True)
            secure(directory, directory=True)
        os.chmod(self.logs, 0o700)
        if self.c.git_ssh_key:
            secure(self.c.git_ssh_key)
            secure(self.c.git_known_hosts)
            if pathlib.Path(self.c.git_ssh_key).stat().st_mode & 0o077:
                raise DeployError("Deploy key must be root-private (0600)")
        if not self.cache.exists():
            self.git("init", "--bare", self.cache)
            self.git("--git-dir", self.cache, "remote", "add", "origin", self.c.repo_url)
        secure(self.cache, directory=True)
        if self.git("--git-dir", self.cache, "remote", "get-url", "origin").strip() != self.c.repo_url:
            raise DeployError("Cache origin does not match configuration")
        if self.c.backup_hook:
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
        for pth in path.glob(f"lib/python3*/site-packages/{DEPS_PTH}"):
            secure(pth)
            deps = pathlib.Path(pth.read_text().strip())
            layer = next((parent for parent in (deps, *deps.parents) if parent.parent == self.venvs), None)
            if layer is None or not DEPS.fullmatch(layer.name):
                raise DeployError("Layered venv points outside dependency venvs")
            self.deps_venv_ok(layer)
        return path

    def deps_venv_ok(self, path):
        path = pathlib.Path(path)
        if path.parent != self.venvs or not DEPS.fullmatch(path.name):
            raise DeployError("Invalid dependency venv path")
        secure(path, directory=True)
        secure(path / COMPLETE)
        if (path / COMPLETE).read_text().strip() != path.name.removeprefix("deps-"):
            raise DeployError("Dependency venv was not completed")
        return path

    def selected(self):
        if not self.current.is_symlink() or not self.runtime_venv.is_symlink():
            raise DeployError("Run bootstrap (pi-provision.sh --release for PisoBot) before deployment")
        target = pathlib.Path(os.readlink(self.current))
        if target.parent != self.releases:
            raise DeployError("Current pointer is outside releases")
        return self.release(target.name), self.venv(os.readlink(self.runtime_venv))

    def head(self):
        result = self.git("ls-remote", "--heads", "--", self.c.repo_url,
                          "refs/heads/" + self.c.branch, timeout=45)
        lines = [line.split("\t") for line in result.splitlines() if "\t" in line]
        if (len(lines) != 1 or len(lines[0]) != 2 or not ci_gate.SHA.fullmatch(lines[0][0])
                or lines[0][1] != "refs/heads/" + self.c.branch):
            raise ci_gate.GateError("Branch did not resolve to one SHA")
        return lines[0][0]

    def properties(self, service=None):
        result = self.command(["systemctl", "show", service or self.c.service, "-p",
                               "LoadState,ActiveState,MainPID,NRestarts,InvocationID,UnitFileState,User,KillMode"])
        return dict(line.split("=", 1) for line in result.splitlines() if "=" in line)

    def python_version(self):
        output = self.command(["/usr/bin/python3", "-c",
                               "import platform, sys; print(*sys.version_info[:2], platform.machine())"])
        major, minor, machine = output.split()
        return int(major), int(minor), machine

    def check_python(self):
        if self.c.python_min:
            required = tuple(int(part) for part in self.c.python_min.split("."))
            if self.python_version()[:2] < required:
                raise DeployError(f"/usr/bin/python3 is older than required {self.c.python_min}")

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
        self.check_python()
        props = self.properties()
        if (props.get("ActiveState") != "active" or props.get("MainPID") in (None, "0")
                or props.get("UnitFileState") != "enabled"):
            raise DeployError("Watcher must already be active and enabled")
        if props.get("KillMode") not in ("control-group", "mixed"):
            raise DeployError("Service KillMode must stop every process before a new start")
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
        token = self.health_token()
        self.command(["systemctl", "start", self.c.service], timeout=60)
        baseline = self.properties()
        pid, invocation = baseline.get("MainPID"), baseline.get("InvocationID")
        restarts = baseline.get("NRestarts")
        if (baseline.get("ActiveState") != "active" or not pid or pid == "0"
                or not invocation or not restarts):
            raise DeployError("Service did not start cleanly")
        deadline, healthy_since, last = time.monotonic() + self.c.health_timeout, None, "no response"
        while time.monotonic() < deadline:
            props = self.properties()
            if (props.get("ActiveState") != "active" or props.get("MainPID") != pid
                    or props.get("InvocationID") != invocation or props.get("NRestarts") != restarts):
                raise DeployError("Service exited or restarted during health check")
            if self.c.health_type == "http":
                healthy, last = self.http_healthy(token)
            else:
                healthy = self.journal_healthy(since, pid, invocation)
            if healthy:
                healthy_since = healthy_since or time.monotonic()
                if time.monotonic() - healthy_since >= self.c.health_stable_seconds:
                    return
            else:
                healthy_since = None
            time.sleep(1)
        if self.c.health_type == "http":
            raise DeployError(f"No stable healthy HTTP response before timeout (last: {last})")
        raise DeployError("No fresh healthy cycle before timeout (portal outages can cause this)")

    def journal_healthy(self, since, pid, invocation):
        output = self.command([
            "journalctl", "--no-pager", "--output=json", "--unit", self.c.service,
            f"--since=@{since}", f"_SYSTEMD_INVOCATION_ID={invocation}", f"_PID={pid}",
        ], timeout=20)
        try:
            messages = [json.loads(line).get("MESSAGE", "") for line in output.splitlines()]
        except ValueError as exc:
            raise DeployError("Cannot parse health journal") from exc
        messages = [message for message in messages if isinstance(message, str)]
        if self.c.health_failure and any(self.c.health_failure in message for message in messages):
            raise DeployError("Service listener reported failure")
        return any(self.c.health_message in message for message in messages)

    def health_token(self):
        if self.c.health_type != "http" or not self.c.health_token_file:
            return None
        token = read_env_keys(self.c.health_token_file, {self.c.health_token_key}).get(self.c.health_token_key)
        if not token or not re.fullmatch(r"[\x21-\x7e]+", token):
            raise DeployError(f"Health token {self.c.health_token_key} is missing or malformed")
        return token

    def http_get(self, token):
        headers = {"Accept": "application/json", "User-Agent": "autodeploy-health"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        request = urllib.request.Request(self.c.health_url, headers=headers)
        with HTTP_OPENER.open(request, timeout=5) as response:
            return response.status, response.read(65536)

    def http_healthy(self, token):
        """Return (healthy, reason); reasons never contain the token or exception text."""
        try:
            status, body = self.http_get(token)
        except urllib.error.HTTPError as exc:
            exc.close()
            return False, f"HTTP {exc.code}"
        except (OSError, ValueError, http.client.HTTPException) as exc:
            return False, type(exc).__name__
        if status != 200:
            return False, f"HTTP {status}"
        try:
            data = json.loads(body)
        except ValueError:
            return False, "invalid JSON"
        if not isinstance(data, dict):
            return False, "non-object JSON"
        for key, expected in self.c.health_expect.items():
            value = data.get(key, MISSING)
            if value is MISSING or value != expected or type(value) is not type(expected):
                return False, f"{key} is not {json.dumps(expected)}"
        return True, "healthy"

    def timeout_for(self, phase):
        value = self.c.test_timeout if phase == "test" else self.c.build_timeout
        return value or self.c.command_timeout

    def sandbox(self, command, source, sha, phase, writable=None, network=False, inputs=None,
                writable_source=False):
        builder = pwd.getpwnam(self.c.build_user)
        scratch = pathlib.Path(tempfile.mkdtemp(dir=self.root / "scratch"))
        unit = f"{self.c.name}-build-{uuid.uuid4().hex}.service"
        if writable is not None:
            writable = pathlib.Path(writable)
            if (writable.parent != self.venvs or writable.is_symlink()
                    or not (ci_gate.SHA.fullmatch(writable.name) or DEPS.fullmatch(writable.name))):
                raise DeployError("Only a new permanent venv may be build-writable")
        if network and writable is None:
            raise DeployError("Network is only for building a new venv")
        save_json(self.build_session, {
            "unit": unit, "scratch": str(scratch), "venv": str(writable) if writable else None,
        })
        timeout = self.timeout_for(phase)
        try:
            if writable is not None:
                set_owner(writable, builder.pw_uid, builder.pw_gid)
            shutil.copytree(source, scratch / "source", symlinks=True)
            if inputs:
                (scratch / "inputs").mkdir()
                for name, text in inputs.items():
                    (scratch / "inputs" / name).write_text(text)
            # Candidate code gets a root-owned, read-only source copy; only these paths are writable.
            set_owner(scratch, 0, 0)
            writable_paths = []
            for name in ("home", "state", "tmp"):
                (scratch / name).mkdir(mode=0o700)
                os.chown(scratch / name, builder.pw_uid, builder.pw_gid)
                writable_paths.append(scratch / name)
            if writable_source:
                # setuptools writes build/ and *.egg-info into the tree it installs from.
                set_owner(scratch / "source", builder.pw_uid, builder.pw_gid)
                writable_paths.append(scratch / "source")
            if writable is not None:
                writable_paths.append(writable)
            environment = BASE_ENV | self.c.test_env | {
                "HOME": str(scratch / "home"), "TMPDIR": str(scratch / "tmp"),
                self.c.state_env: str(scratch / "state"),
            }
            options = [
                f"User={self.c.build_user}", f"Group={builder.pw_gid}", "UMask=0022",
                f"WorkingDirectory={scratch / 'source'}", "NoNewPrivileges=yes",
                "ProtectSystem=strict", "ProtectHome=yes", "PrivateTmp=yes",
                "PrivateDevices=yes", "ProtectKernelTunables=yes", "ProtectControlGroups=yes",
                "RestrictSUIDSGID=yes", "KillMode=control-group", "TasksMax=128",
                "MemoryMax=1200M", f"RuntimeMaxSec={timeout}",
                "ReadWritePaths=" + " ".join(str(path) for path in writable_paths),
                f"InaccessiblePaths=-{self.c.state_dir} -{self.c.env_file}"
                + "".join(f" -{path}" for path in (self.c.health_token_file, self.c.alert_env_file,
                                                   self.c.git_ssh_key) if path),
            ]
            if not network:
                options.append("PrivateNetwork=yes")
            args = ["systemd-run", "--quiet", "--wait", "--pipe", "--collect",
                    "--service-type=exec", f"--unit={unit}"]
            for option in options:
                args.extend(["--property", option])
            payload = ["/usr/bin/env", "-i", *[f"{key}={value}" for key, value in environment.items()]]
            payload.extend(str(arg).replace("{source}", str(scratch / "source"))
                           .replace("{inputs}", str(scratch / "inputs")) for arg in command)
            # systemd expands $VAR and ${VAR} in transient ExecStart arguments (it emptied
            # ${#requirements[@]} and silently skipped installs); "$$" is its literal "$".
            args.extend(arg.replace("$", "$$") for arg in payload)
            self.command(args, timeout=timeout + 30, log=self.logs / f"{sha}-{phase}.log",
                         label=f"{phase} {sha[:12]}")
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
            if (venv.parent != self.venvs or venv.is_symlink()
                    or not (ci_gate.SHA.fullmatch(venv.name) or DEPS.fullmatch(venv.name))):
                raise DeployError("Invalid interrupted venv")
            if venv.exists():
                set_owner(venv, 0, 0)
        if scratch.is_symlink():
            raise DeployError("Interrupted scratch root is a symlink")
        if scratch.exists():
            shutil.rmtree(scratch)
        self.build_session.unlink()
        fsync_dir(self.root)

    def manifests(self):
        return self.c.locks() if self.c.install_mode == "lock" else self.c.requirements

    def pip_options(self):
        options = []
        if self.c.require_hashes:
            options.append("--require-hashes")
        if self.c.install_mode == "lock":
            options.append("--no-deps")
        if self.c.only_binary:
            options.append("--only-binary=:all:")
        return options

    def requirements_equal(self, left, right):
        for name in self.manifests():
            a, b = left / name, right / name
            if a.is_symlink() or b.is_symlink() or not a.is_file() or not b.is_file():
                return False
            if a.read_bytes() != b.read_bytes():
                return False
        return True

    def pyproject(self, target):
        path = target / "pyproject.toml"
        if path.is_symlink() or not path.is_file():
            return None
        try:
            return tomllib.loads(path.read_text())
        except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
            raise DeployError("Invalid pyproject.toml") from exc

    @staticmethod
    def specs(values, what):
        if not isinstance(values, list) or not all(
                isinstance(spec, str) and spec.strip() and not spec.lstrip().startswith("-")
                and "\n" not in spec and len(spec) <= 300 for spec in values):
            raise DeployError(f"Invalid {what} requirement specifiers")
        return values

    def parse_lock(self, name, data):
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise DeployError(f"Invalid UTF-8 in lock file {name}") from exc
        entries, current = [], []
        for raw in text.splitlines():
            stripped = raw.strip()
            if not stripped or stripped.startswith("#"):
                continue
            code = re.split(r"(?:^|\s)#", raw, maxsplit=1)[0].rstrip()
            if code.endswith("\\"):
                current.append(code[:-1].strip())
            else:
                current.append(code.strip())
                entry = " ".join(part for part in current if part)
                if entry:
                    entries.append(entry)
                current = []
        if current:
            raise DeployError(f"Dangling line continuation in lock file {name}")
        if self.c.require_hashes and not entries:
            raise DeployError(f"Lock file {name} has no pinned requirements")
        packages = set()
        hash_opt = SHA256_HASH if self.c.require_hashes else ANY_HASH
        for entry in entries:
            try:
                tokens = shlex.split(entry)
            except ValueError as exc:
                raise DeployError(f"Malformed entry in lock file {name}") from exc
            if not tokens or tokens[0].startswith("-"):
                raise DeployError(f"Invalid lock file requirement specifiers in {name}")
            first_opt = next((i for i, tok in enumerate(tokens) if tok.startswith("-")), len(tokens))
            spec_tokens, opt_tokens = tokens[:first_opt], tokens[first_opt:]
            spec = " ".join(spec_tokens)
            if len(spec) > 300 or "@" in spec or "://" in spec:
                raise DeployError(f"Invalid lock file requirement specifiers in {name}")
            if len(spec_tokens) > 1 and ";" not in spec:
                raise DeployError(f"Invalid lock file requirement specifiers in {name}")
            if any(not hash_opt.fullmatch(tok) for tok in opt_tokens):
                raise DeployError(f"Disallowed pip option in lock file {name}")
            head = spec.split(";", 1)[0].strip()
            if self.c.require_hashes and (not PINNED_REQ.fullmatch(head) or not opt_tokens):
                raise DeployError(f"Lock file {name} must pin == versions with --hash=sha256:...")
            packages.add(normalize_pkg(head))
        return packages

    def dependency_inputs(self, target):
        """Files to install into the dependency/runtime venv, generated inputs, and their content key."""
        major, minor, machine = self.python_version()
        options = " ".join(self.pip_options())
        header = f"{major}.{minor} {machine} {self.c.install_mode}" + (f" {options}" if options else "")
        digest = hashlib.sha256((header + "\n").encode())
        files, inputs = [], {}
        locked_packages = set()

        def add(name, data):
            digest.update(f"{name} {len(data)}\n".encode() + data)

        project = self.pyproject(target)
        if self.c.install_mode == "requirements":
            for name in self.c.requirements:
                path = target / name
                if path.is_symlink() or not path.is_file():
                    raise DeployError(f"Missing requirements file {name}")
                add(name, path.read_bytes())
                files.append("{source}/" + name)
        elif self.c.install_mode == "lock":
            for name in self.c.locks():
                path = target / name
                if path.is_symlink() or not path.is_file():
                    raise DeployError(f"Missing lock file {name}")
                data = path.read_bytes()
                locked_packages |= self.parse_lock(name, data)
                add(name, data)
                files.append("{source}/" + name)
        else:
            locks = self.c.locks()
            present = [name for name in locks
                       if (target / name).is_file() and not (target / name).is_symlink()]
            if present and len(present) != len(locks):
                missing = next(name for name in locks if name not in present)
                raise DeployError(f"Missing lock file {missing}")
            if present:
                for name in locks:
                    data = (target / name).read_bytes()
                    locked_packages |= self.parse_lock(name, data)
                    add(name, data)
                    files.append("{source}/" + name)
            else:
                table = (project or {}).get("project", {})
                if not project or "dependencies" in table.get("dynamic", []):
                    raise DeployError("No lock file and no static pyproject dependencies")
                specs = list(self.specs(table.get("dependencies", []), "project"))
                optional = table.get("optional-dependencies", {})
                for extra in self.c.pyproject_extras:
                    if extra not in optional:
                        raise DeployError(f"pyproject has no [{extra}] extra")
                    specs += self.specs(optional[extra], f"[{extra}]")
                inputs["project.txt"] = "\n".join(specs) + "\n"
        if self.c.app_install:
            # --no-build-isolation needs the build backend inside the dependency layer.
            build = self.specs(
                (project or {}).get("build-system", {}).get("requires", ["setuptools>=40.8.0"]),
                "build-system")
            if self.c.require_hashes:
                missing = sorted({normalize_pkg(spec) for spec in build} - locked_packages)
                if missing:
                    raise DeployError(
                        f"Hashed lock is missing build-system requirements: {', '.join(missing)}")
            else:
                inputs["build.txt"] = "\n".join(build) + "\n"
        for name in sorted(inputs):
            add(name, inputs[name].encode())
            files.append("{inputs}/" + name)
        return files, inputs, digest.hexdigest()

    def fresh_venv(self, path):
        if path.exists() or path.is_symlink():
            # An interrupted build is never treated as a verified environment.
            secure(path, directory=True)
            shutil.rmtree(path)
        path.mkdir(mode=0o755)
        return path

    def environment(self, target, previous=None, previous_venv=None):
        sha = target.name
        files, inputs, key = self.dependency_inputs(target)
        options = self.pip_options()
        if not self.c.app_install:
            if previous is not None and self.requirements_equal(previous, target):
                return previous_venv, None
            venv = self.fresh_venv(self.venvs / sha)
            self.log(f"BUILD {sha}; permanent unprivileged venv")
            self.sandbox(["/bin/bash", "-euc", BUILD_VENV, "autodeploy-build", str(venv),
                          *options, "--", *files],
                         target, sha, "build", writable=venv, network=True, inputs=inputs)
            sync_tree(venv)
            fsync_dir(self.venvs)
            return venv, None
        deps = self.venvs / f"deps-{key}"
        if deps.exists() or deps.is_symlink():
            secure(deps, directory=True)
        if (deps / COMPLETE).is_file():
            self.log(f"REUSE dependency venv deps-{key[:12]}; dependency inputs unchanged")
        else:
            self.fresh_venv(deps)
            self.log(f"BUILD dependency venv deps-{key[:12]} for {sha}")
            self.sandbox(["/bin/bash", "-euc", BUILD_VENV, "autodeploy-deps", str(deps),
                          *options, "--", *files],
                         target, sha, "deps", writable=deps, network=True, inputs=inputs)
            sync_tree(deps)
            with open(deps / COMPLETE, "w") as handle:
                handle.write(key + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            fsync_dir(deps)
            fsync_dir(self.venvs)
        self.deps_venv_ok(deps)
        app = self.fresh_venv(self.venvs / sha)
        self.log(f"INSTALL {sha} into its own venv (--no-deps --force-reinstall)")
        self.sandbox(["/bin/bash", "-euc", APP_INSTALL, "autodeploy-install", str(app), str(deps), "{source}"],
                     target, sha, "install", writable=app, writable_source=True)
        sync_tree(app)
        fsync_dir(self.venvs)
        return self.venv(app), deps

    def prepare(self, sha, previous=None, previous_venv=None):
        self.git("--git-dir", self.cache, "fetch", "--no-tags", "origin", "refs/heads/" + self.c.branch)
        if previous is not None:
            self.git("--git-dir", self.cache, "merge-base", "--is-ancestor", previous.name, sha)
        self.git("--git-dir", self.cache, "merge-base", "--is-ancestor", sha, "FETCH_HEAD")
        target = self.releases / sha
        if not target.exists():
            self.git("--git-dir", self.cache, "worktree", "add", "--detach", target, sha)
            fsync_dir(self.releases)
        target = self.release(sha)
        venv, deps = self.environment(target, previous, previous_venv)
        self.sandbox([arg.replace("{python}", str(venv / "bin/python")) for arg in self.c.test_command],
                     target, sha, "test")
        self.log(f"TESTED {sha}; isolated suite passed")
        sync_tree(target)
        metadata = {"venv": str(venv), "staged_at": time.time()}
        if deps:
            metadata["deps_venv"] = str(deps)
        save_json(self.meta / f"{sha}.json", metadata)
        return target, venv

    def bootstrap(self, sha):
        """Fresh install: build and test an approved SHA, then create the pointers. Never starts it."""
        if not isinstance(sha, str) or not ci_gate.SHA.fullmatch(sha):
            raise DeployError("Invalid approved SHA")
        if self.current.is_symlink() and pathlib.Path(os.readlink(self.current)) != self.releases / sha:
            raise DeployError("Already initialized with another release; use run or rollback")
        props = self.properties()
        if props.get("MainPID", "0") != "0" or props.get("ActiveState") not in ("inactive", "failed"):
            raise DeployError("Stop the service before bootstrap")
        if not pathlib.Path(self.c.state_dir).is_dir():
            raise DeployError("App state directory is missing")
        if pwd.getpwnam(self.c.build_user).pw_uid == 0:
            raise DeployError("Use a separate unprivileged build account")
        self.check_python()
        target, venv = self.prepare(sha)
        for link, value in ((self.runtime_venv, venv), (self.current, target)):
            if link.exists() or link.is_symlink():
                if not link.is_symlink() or pathlib.Path(os.readlink(link)) != value:
                    raise DeployError("Bootstrap would replace an existing unexpected pointer")
            else:
                switch(link, value)
        metadata = read_json(self.meta / f"{sha}.json")
        metadata["deployed_at"] = time.time()
        save_json(self.meta / f"{sha}.json", metadata)
        self.log(f"BOOTSTRAPPED {sha}; enable and start {self.c.service} to go live")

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
            if self.c.backup_hook:
                self.command(self.c.backup_hook, env={
                    "AUTODEPLOY_CURRENT": str(previous), "AUTODEPLOY_VENV": str(previous_venv),
                    "AUTODEPLOY_SHA": target.name,
                    "AUTODEPLOY_STATE_DIR": self.c.state_dir, "AUTODEPLOY_ENV_FILE": self.c.env_file,
                }, log=self.logs / f"{target.name}-backup.log", label="backup hook")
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
        self.restart_dependents(f"Deployed {target.name[:12]}")
        return previous.name

    def restart_dependents(self, reason):
        """Restart services that load this app's runtime venv. Failure alerts; it never rolls back."""
        failed = []
        for unit in self.c.restart_after:
            try:
                self.command(["systemctl", "restart", unit], timeout=180)
                if self.properties(unit).get("ActiveState") != "active":
                    raise DeployError(f"{unit} is not active after restart")
                self.log(f"RESTARTED dependent {unit}")
            except DeployError:
                failed.append(unit)
        if failed:
            self.log(f"ERROR dependent restart failed: {', '.join(failed)}")
            self.alert(f"{reason}, but restarting {', '.join(failed)} failed; app kept; intervene")
        return not failed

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
            values = read_env_keys(self.c.alert_env_file or self.c.env_file,
                                   {self.c.alert_token_key, self.c.alert_chat_key})
            token, chat = values.get(self.c.alert_token_key), values.get(self.c.alert_chat_key)
            if not token or not chat:
                raise DeployError("Alert credentials are missing")
            body = urllib.parse.urlencode({"chat_id": chat, "text": message[:3500]}).encode()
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
        used = {str(self.selected()[1])}
        for path in self.meta.glob("*.json"):
            metadata = read_json(path)
            used.update(str(metadata[key]) for key in ("venv", "deps_venv") if metadata.get(key))
        for path in self.venvs.iterdir():
            if (path.is_dir() and not path.is_symlink() and str(path) not in used
                    and (ci_gate.SHA.fullmatch(path.name) or DEPS.fullmatch(path.name))):
                secure(path, directory=True)
                shutil.rmtree(path)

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
        if self.c.ci_gate:
            try:
                if not ci_gate.passed(self.c.repository, self.c.branch, sha,
                                      self.c.ci_workflow, self.c.ci_job):
                    self.log(f"WAIT {sha}; no qualifying successful push CI")
                    return
            except ci_gate.GateError as exc:
                data["wait_until"] = time.time() + getattr(exc, "retry_after", 300)
                save_json(self.status, data)
                self.log(f"WAIT {sha}; GitHub API unavailable, backing off")
                return
        else:
            self.log(f"CANDIDATE {sha}; no CI gate configured, the sandboxed suite is the gate")
        try:
            target, venv = self.prepare(sha, previous, previous_venv)
            if self.head() != sha:
                self.log(f"WAIT {sha}; newer main superseded staged candidate")
                return
            self.preflight()
            previous_sha = self.transaction(target, venv)
        except (DeployError, OSError) as exc:
            self.record_failure(sha)
            reason = str(exc) if isinstance(exc, DeployError) else type(exc).__name__
            self.alert(f"Deployment {sha[:12]} failed; "
                       + ("recovery journal remains; intervene" if self.journal.exists()
                          else "previous release retained") + "\n" + reason[:2500])
            raise DeployError(reason) from exc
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
    bootstrap = commands.add_parser("bootstrap")
    bootstrap.add_argument("--sha", required=True)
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
            if args.mode == "bootstrap":
                controller.bootstrap(args.sha)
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
                    target, target.name, "test")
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
