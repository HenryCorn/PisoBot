import hashlib
from importlib.util import module_from_spec, spec_from_file_location
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


spec = spec_from_file_location("receiver", Path(__file__).with_name("backup-receiver.py"))
receiver = module_from_spec(spec)
spec.loader.exec_module(receiver)


class ReceiverTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.sample = b"synthetic ciphertext"
        self.sha = hashlib.sha256(self.sample).hexdigest()
        self.name = "pisobot-20261209T000000Z-1"

    def invoke(self, action, name=None, data=b""):
        out = io.BytesIO()
        receiver.receive(self.root, f"{action} {name or self.name} {self.sha}", io.BytesIO(data), out)
        return out.getvalue()

    def test_publish_requires_upload_then_leaves_immutable_named_pair(self):
        with self.assertRaises(ValueError):
            self.invoke("commit")
        self.invoke("put", data=self.sample)
        self.assertFalse((self.root / self.name).exists())
        self.assertEqual(self.sample, self.invoke("get"))
        self.invoke("commit")
        self.assertEqual(self.sample, self.invoke("get"))
        directory = self.root / self.name
        self.assertTrue((directory / "RESTORE-VERIFIED").is_file())
        self.assertEqual(self.sha + "\n", (directory / f"{self.name}.age.sha256").read_text())
        with self.assertRaises(ValueError):
            self.invoke("put", data=self.sample)

    def test_failed_or_abandoned_upload_cannot_prune_verified_backup(self):
        self.invoke("put", data=self.sample)
        self.invoke("commit")
        another = "pisobot-20261209T000001Z-1"
        with self.assertRaises(ValueError):
            self.invoke("put", another, data=b"wrong")
        with patch.object(receiver, "MAX_ARCHIVE", 1), self.assertRaises(ValueError):
            self.invoke("put", another, data=self.sample)
        self.invoke("put", another, data=self.sample)
        self.assertFalse((self.root / another).exists())
        self.assertEqual(self.sample, self.invoke("get"))

    def test_retention_keeps_the_latest_verified_publications(self):
        with patch.object(receiver, "KEEP", 2):
            for name in ("pisobot-20261209T000002Z-1", "pisobot-20261209T000001Z-1", self.name):
                self.invoke("put", name, self.sample)
                self.invoke("commit", name)
        self.assertFalse((self.root / "pisobot-20261209T000002Z-1").exists())
        self.assertEqual(self.sample, self.invoke("get"))

    def test_only_fixed_commands_and_private_directory_are_accepted(self):
        for command in ("id", "internal-sftp", f"get ../../anything {self.sha}",
                        f"get {self.name} {self.sha}; ls"):
            with self.subTest(command=command), self.assertRaises(ValueError):
                receiver.receive(self.root, command, io.BytesIO(), io.BytesIO())
        self.root.chmod(0o755)
        with self.assertRaises(ValueError):
            self.invoke("put", data=self.sample)
