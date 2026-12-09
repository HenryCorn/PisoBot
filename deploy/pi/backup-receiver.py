#!/usr/bin/python3
"""Forced SSH command for encrypted, read-back-verified backups. No shell or SFTP."""

import fcntl
import hashlib
import os
from pathlib import Path
import re
import shutil
import socket
import stat
import sys
import tempfile

ROOT = Path("/srv/pisobot-backups")
KEEP = 14
MAX_ARCHIVE = 512 * 1024**2
MAX_TOTAL = 2 * 1024**3
MIN_FREE = 1024**3
NAME = r"pisobot-[0-9]{8}T[0-9]{6}Z-[0-9]{1,12}"
PUBLISHED = re.compile(NAME)
COMMAND = re.compile(rf"(put|get|commit) ({NAME}) ([a-f0-9]{{64}})")


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def receive(root, command, stdin, stdout):
    # The SSH key is not an administrator: only this process can name/change files.
    if command != "info" and not COMMAND.fullmatch(command):
        raise ValueError("Unsupported backup command")
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o700 or info.st_uid != os.getuid():
        raise ValueError("Backup directory must be owned by the receiver, mode 700")
    if command == "info":
        machine = Path("/etc/machine-id").read_text().strip()
        if not re.fullmatch(r"[a-f0-9]{32}", machine):
            raise ValueError("Missing machine identity")
        stdout.write(f"{socket.gethostname().split('.', 1)[0]} {machine}\n".encode())
        return
    action, name, expected = COMMAND.fullmatch(command).groups()
    with (root / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        pending = root / ".pending"
        published = root / name
        if action == "put":
            if published.exists():
                raise ValueError("Backup name already published")
            # At most one pending upload, even after a client dies. Never prune verified backups on put.
            if pending.exists():
                shutil.rmtree(pending)
            for abandoned in root.glob(".upload-*"):
                shutil.rmtree(abandoned)
            used = sum(p.stat().st_size for d in root.iterdir() if PUBLISHED.fullmatch(d.name)
                       for p in d.iterdir())
            limit = min(MAX_ARCHIVE, MAX_TOTAL - used, shutil.disk_usage(root).free - MIN_FREE)
            with tempfile.TemporaryDirectory(prefix=".upload-", dir=root) as tmp:
                candidate = Path(tmp) / name
                candidate.mkdir(mode=0o700)
                archive = candidate / f"{name}.age"
                size, digest = 0, hashlib.sha256()
                with archive.open("xb") as dest:
                    while block := stdin.read(1024**2):
                        size += len(block)
                        if size > limit:
                            raise ValueError("Backup exceeds size limit or available disk budget")
                        dest.write(block)
                        digest.update(block)
                    if not size or digest.hexdigest() != expected:
                        raise ValueError("Uploaded ciphertext checksum mismatch")
                    dest.flush()
                    os.fsync(dest.fileno())
                with (candidate / f"{name}.age.sha256").open("x") as checksum:
                    checksum.write(expected + "\n")
                    checksum.flush()
                    os.fsync(checksum.fileno())
                sync_dir(candidate)
                candidate.rename(pending)
                sync_dir(root)
        else:
            directory = published if action == "get" and published.is_dir() else pending
            archive = directory / f"{name}.age"
            if not archive.is_file() or (directory / f"{name}.age.sha256").read_text().strip() != expected:
                raise ValueError("Requested backup checksum does not match")
            if action == "get":
                with archive.open("rb") as source:
                    shutil.copyfileobj(source, stdout)
            else:
                if published.exists():
                    raise ValueError("Backup name already published")
                with (directory / "RESTORE-VERIFIED").open("x") as marker:
                    os.fsync(marker.fileno())
                sync_dir(directory)
                directory.rename(published)
                sync_dir(root)
                # Use receiver publication time, not a date supplied by the SSH client.
                verified = sorted((p for p in root.iterdir() if PUBLISHED.fullmatch(p.name)),
                                  key=lambda p: (p / "RESTORE-VERIFIED").stat().st_mtime_ns, reverse=True)
                for old in verified[KEEP:]:
                    shutil.rmtree(old)
                sync_dir(root)


if __name__ == "__main__":
    os.umask(0o077)
    try:
        receive(ROOT, os.environ.get("SSH_ORIGINAL_COMMAND", ""), sys.stdin.buffer, sys.stdout.buffer)
    except (ValueError, OSError) as exc:
        sys.exit(f"Backup receiver refused: {exc}")
