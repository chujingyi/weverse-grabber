import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from keygen import issue, public_hex
import license_client as client


class OfflineLicenseTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Path(directory.name) / "usage.sqlite3"
        self.key = Ed25519PrivateKey.generate()
        self.machine = "a" * 64
        self.code = issue(self.key, self.machine, "single")
        for name, value in [("PUBLIC_KEY_HEX", public_hex(self.key)), ("device_id", lambda: self.machine)]:
            mock = patch.object(client, name, value)
            mock.start()
            self.addCleanup(mock.stop)

    def ask(self, action, **kwargs):
        return client.ask(action, self.code, state_path=self.db, **kwargs)

    def test_copied_license_cannot_activate_other_device(self):
        self.assertEqual(self.ask("activate"), "single")
        with patch.object(client, "device_id", return_value="b" * 64):
            with self.assertRaisesRegex(client.LicenseError, "其他设备"):
                self.ask("activate")

    def test_tampered_license_is_rejected(self):
        index = len(client.PREFIX) + 5
        changed = self.code[:index] + ("A" if self.code[index] != "A" else "B") + self.code[index+1:]
        with self.assertRaisesRegex(client.LicenseError, "签名无效"):
            client.verify(changed)

    def test_single_use_concurrent_begin_and_restart(self):
        barrier = threading.Barrier(2)

        def begin(attempt):
            barrier.wait(timeout=5)
            try:
                self.ask("begin", attempt=attempt)
                return attempt
            except client.LicenseError:
                return None

        with ThreadPoolExecutor(max_workers=2) as executor:
            winners = [value for value in executor.map(begin, ["1" * 32, "2" * 32]) if value]
        self.assertEqual(len(winners), 1)
        with self.assertRaisesRegex(client.LicenseError, "待确认"):
            self.ask("check")
        self.ask("finish", attempt=winners[0], outcome="success")
        with self.assertRaisesRegex(client.LicenseError, "已使用"):
            self.ask("activate")

    def test_confirmed_no_reservation_releases_pending_but_not_spent(self):
        attempt = "1" * 32
        self.ask("begin", attempt=attempt)
        self.ask("confirm_rejected")
        self.ask("begin", attempt=attempt)
        self.ask("finish", attempt=attempt, outcome="success")
        with self.assertRaises(client.LicenseError):
            self.ask("confirm_rejected")


if __name__ == "__main__":
    unittest.main()
