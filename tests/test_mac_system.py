"""只在隔离的 GitHub Mac 上创建随机测试钥匙串项目，不访问现场设备凭据。"""
from __future__ import annotations

import ctypes
import errno
import json
import os
import ssl
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from core import file_commit, mac_system, paths, updates
from core.capture_power import request_capture_power
from core.device_credentials import system_vault
from core.network import https_context
from device_fixtures import LabDevice


class MacUpdates(unittest.TestCase):
    def setUp(self):
        self.release = updates.MacRelease("3.1.0")
        name = updates.mac_asset_name(self.release.version)
        self.data = {
            "tag_name": "v3.1.0", "prerelease": False, "draft": False,
            "assets": [
                dict(name=item, state="uploaded", size=100,
                     browser_download_url=f"{updates.WEB}/download/v3.1.0/{item}")
                for item in (name, name + ".sha256", "RGB_Capture-v3.1.0-windows-x86_64.zip")
            ],
        }

    def check(self, current="3.0.2"):
        with patch.object(updates, "_read", return_value=json.dumps(self.data).encode()):
            return updates.check_mac_latest(current)

    def test_requires_matching_mac_archive_and_checksum(self):
        self.assertEqual(self.check(), self.release)
        self.assertEqual(self.release.page, updates.WEB + "/tag/v3.1.0")
        self.assertIsNone(self.check("3.1.0"))
        self.assertIsNone(self.check("3.2"))
        self.data["assets"].pop(1)
        with self.assertRaises(updates.UpdateError):
            self.check()
        self.data["assets"].pop(0)
        with self.assertRaises(updates.UpdateError):
            self.check()

    def test_rejects_bad_urls_duplicates_and_previews(self):
        for bad in ({"size": 0}, {"state": "new"}, {"browser_download_url": "https://example.invalid/a"}):
            with self.subTest(bad=bad), patch.dict(self.data["assets"][0], bad):
                with self.assertRaises(updates.UpdateError):
                    self.check()
        for key in ("draft", "prerelease"):
            with patch.dict(self.data, {key: True}), self.assertRaises(updates.UpdateError):
                self.check()
        self.data["assets"].append(self.data["assets"][0])
        with self.assertRaises(updates.UpdateError):
            self.check()


class CaptureFiles(unittest.TestCase):
    def test_save_does_not_replace_conflicting_photo(self):
        with tempfile.TemporaryDirectory() as folder:
            staged = Path(folder) / "临时文件.png"
            target = Path(folder) / "麦穗 1.png"
            staged.write_bytes(b"original")
            file_commit.commit_new_file(staged, target)
            staged.unlink(missing_ok=True)  # 调用方在 finally 清理硬链接回退留下的路径。
            staged.write_bytes(b"other")
            with self.assertRaises(FileExistsError):
                file_commit.commit_new_file(staged, target)
            self.assertEqual(target.read_bytes(), b"original")
            self.assertEqual(staged.read_bytes(), b"other")

    @unittest.skipUnless(sys.platform == "darwin", "需要 macOS 排他重命名接口")
    def test_unsupported_exclusive_rename_still_protects_original(self):
        with patch.object(file_commit, "_rename_exclusive") as api, patch.object(
                file_commit.ctypes, "get_errno", return_value=errno.ENOTSUP):
            api.return_value.return_value = -1
            self.test_save_does_not_replace_conflicting_photo()

    def test_frozen_mac_keeps_data_outside_bundle(self):
        with patch.object(sys, "frozen", True, create=True), patch.object(sys, "platform", "darwin"):
            self.assertEqual(paths.user_data_dir(), Path.home() / "Library/Application Support/RGB Capture")
            self.assertIsInstance(system_vault(), mac_system.MacVault)


@unittest.skipUnless(sys.platform == "darwin", "需要 macOS 系统框架")
class MacNativeTests(unittest.TestCase):
    def test_requires_tls_verification(self):
        context = https_context()
        self.assertTrue(context.check_hostname)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)

    def test_both_sleep_requests_released(self):
        def count():
            listing = subprocess.check_output(["/usr/bin/pmset", "-g", "assertions"])
            return sum(b"RGB Capture streaming" in s and f"pid {os.getpid()}(".encode() in s
                       for s in listing.splitlines())

        def expect(number):
            deadline = time.monotonic() + 4
            while count() != number and time.monotonic() < deadline:
                time.sleep(0.1)
            self.assertEqual(count(), number)

        before = count()
        with ExitStack() as cleanup:
            self.assertTrue(request_capture_power(cleanup))
            expect(before + 2)
        expect(before)

    @unittest.skipUnless(os.getenv("GITHUB_ACTIONS") == "true", "仅在 GitHub 的临时运行器写入测试钥匙串")
    def test_keychain_device_grant_survives_restart(self):
        service = "com.spicyfishpro.rgb-capture.test." + uuid4().hex
        vault = mac_system.MacVault(service)
        self.assertIsNone(vault.read())
        lab = LabDevice()
        lab.vault = vault
        client = lab.start()
        lab.application = json.loads(client.application())
        try:
            with self.assertRaises(OSError):
                vault.save(b"duplicate", first=True)
            self.assertEqual(client.application(), lab.start().application())
            lab.grant = lab.sign()
            client.install(lab.grant, lab.public)
            self.assertEqual(lab.start().check(), client.device_id)
            self.assertEqual(lab.actions, [])
        finally:
            with ExitStack() as stack:
                api = mac_system._security()
                mac_system._signature(api.SecItemDelete, ctypes.c_int32, mac_system._Ref)
                query = mac_system._attributes(stack, **mac_system._identity(service))
                mac_system._check(api.SecItemDelete(query))
        self.assertIsNone(vault.read())
