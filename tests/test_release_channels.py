import importlib.util
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import build_channels
import license_legacy
import release_info


class ReleaseChannelTest(unittest.TestCase):
    def test_tag_only_publishes_to_its_channel_repository(self):
        repositories = release_info.CHANNEL_REPOSITORIES
        for version, channel in (("0.4.3", "legacy"), ("0.5.0", "bound")):
            for destination in repositories:
                with self.subTest(version=version, destination=destination):
                    self.assertEqual(
                        release_info.release_route(
                            "v" + version, tagged=True, repository=repositories[destination]
                        ),
                        (version, channel, channel == destination),
                    )
            self.assertEqual(
                release_info.release_route(version, tagged=False, repository=repositories[channel]),
                (version, channel, False),
            )

    def test_staged_updater_uses_its_channel_and_rejects_other_installers(self):
        source = build_channels.ROOT
        with TemporaryDirectory() as directory, patch.object(build_channels, "ROOT", Path(directory)):
            for name in (
                "app.py", "wvs_api.py", "release_info.py", "package_check.py",
                "license_legacy.py", "license_client.py", "license_public.py",
            ):
                shutil.copy2(source / name, directory)
            (Path(directory) / "assets").mkdir()

            for channel, previous, latest, other in (
                ("legacy", "0.4.3", "v0.4.4", "v0.5.1"),
                ("bound", "0.5.0", "v0.5.1", "v0.4.4"),
            ):
                with self.subTest(channel=channel):
                    stage = build_channels.stage(channel, previous)
                    for shared in ("app.py", "wvs_api.py"):
                        self.assertEqual((stage / shared).read_bytes(), (source / shared).read_bytes())
                    spec = importlib.util.spec_from_file_location("review_stage", stage / "release_info.py")
                    updater = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(updater)
                    self.assertEqual(updater.APP_VERSION, previous)
                    self.assertEqual(updater.UPDATE_REPOSITORY, release_info.CHANNEL_REPOSITORIES[channel])
                    self.assertEqual((stage / "license_legacy.py").exists(), channel == "legacy")
                    self.assertEqual((stage / "license_client.py").exists(), channel == "bound")
                    asset = {"name": f"installer-{channel}.exe", "size": 10, "state": "uploaded"}
                    update = updater.available_update({"tag_name": latest, "assets": [asset]}, "win32")
                    self.assertEqual(update.filename, asset["name"])
                    with self.assertRaises(ValueError):
                        updater.available_update({"tag_name": other, "assets": [asset]}, "win32")
                    with self.assertRaises(ValueError):
                        updater.available_update(
                            {"tag_name": latest, "assets": [{**asset, "name": "unmarked.exe"}]}, "win32"
                        )
            with self.assertRaises(ValueError):
                build_channels.stage("legacy", "0.5.0")


class LegacyMigrationTest(unittest.TestCase):
    def test_consumed_codes_from_old_config_remain_spent_after_upgrade(self):
        with TemporaryDirectory() as directory, patch.object(license_legacy, "SECRET", "test-only"):
            state_path = Path(directory) / "usage.sqlite3"

            def fixture(serial):
                groups = [serial[:4], serial[4:8], serial[8:], license_legacy._key_derive(serial, True)]
                return "-".join(groups)

            spent = fixture("TEST2345ABCD")
            unused = fixture("TEST2345EFGH")
            with self.assertRaisesRegex(license_legacy.LicenseError, "已使用"):
                license_legacy.ask("activate", spent, state_path=state_path, used_keys=[spent.lower()])
            # 拒绝激活不能回滚迁移。即使之后没有旧配置，旧码也已在数据库核销。
            with self.assertRaisesRegex(license_legacy.LicenseError, "已使用"):
                license_legacy.ask("begin", spent, state_path=state_path, attempt="a" * 32)
            self.assertEqual(license_legacy.ask("activate", unused, state_path=state_path), "single")
