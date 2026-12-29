"""离线发行端和临时安装目录。每轮生成独立测试密钥，不接受真实设备凭据。"""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from core import update_install as install
from core import update_package as pkg
from core import updates


def write(path: Path, content: bytes):
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_bytes(content)


def create_app(root, version):
    for name in pkg.REQUIRED | {"_internal/copied.dll"}:
        write(root / name, (name + version).encode())
    write(root / pkg.INFO, json.dumps({"app_version": version, "git_commit": "a"*40}).encode())
    write(root / pkg.MANIFEST, json.dumps(pkg.installed_files(root)).encode())


def contents(root):
    return {p.relative_to(root).as_posix(): p.read_bytes()
            for p in root.rglob("*") if p.is_file() and not any(
                part.startswith(".rgb-update-") for part in p.parts)}


class Response(io.BytesIO):
    def __init__(self, body, url, size=None):
        super().__init__(body)
        self.url = url
        self.status = 200
        self.headers = {"Content-Length": str(len(body) if size is None else size)}

    def geturl(self):
        return self.url


class InstalledClientTests(unittest.TestCase):
    def test_original_updater_with_and_without_separate_network_module(self):
        with patch.object(sys, "path", sys.path.copy()):
            from scripts.check_windows_update import installed_client

        for version, separate in (("3.0.2", False), ("3.0.3", True)):
            with self.subTest(version=version), patch("PyInstaller.archive.readers.CArchiveReader") as reader:
                reader.return_value.toc = {"PYZ.pyz": None}
                pyz = reader.return_value.open_embedded_archive.return_value
                sources = {name: "" for name in ("core.update_package", "core.update_delta", "core.update_install")}
                if separate:
                    sources["core.network"] = "https_opener = 'from original package'"
                    sources["core.updates"] = "from .network import https_opener"
                else:
                    sources["core.updates"] = "https_opener = 'inline'"
                pyz.toc = sources
                pyz.extract.side_effect = sources.__getitem__
                with installed_client(Path("original"), version) as client:
                    self.assertEqual(client.https_opener, "from original package" if separate else "inline")
                self.assertNotIn("_installed_capture.network", sys.modules)


class Releases(unittest.TestCase):
    def info(self, version="2.10"):
        release = updates.Release(version)
        return {"tag_name": "v" + version, "draft": False, "prerelease": False,
                "assets": [{"name": release.name, "browser_download_url": release.url,
                            "state": "uploaded", "size": 200, "digest": "sha256:" + "a"*64}]}

    def test_only_newer_stable_versions_and_correct_asset(self):
        for current, latest, expected in (("2.9", "2.10", True), ("2.10", "2.9", False),
                                          ("2.9", "3.0", True), ("2.10", "3.0", True),
                                          ("3.0", "2.10", False), ("3.0", "3.0", False),
                                          ("3.0.0", "3.0", False), ("3.0", "3.0.1", True),
                                          ("3.1", "3.1.1", True), ("3.1.1", "3.1", False),
                                          ("3.1.1", "3.1.1", False),
                                          ("3.1.1", "3.1.2", True), ("3.1.2", "3.1.1", False),
                                          ("3.1.2", "3.1.2", False),
                                          ("2.9.0", "2.9", False), ("2.9", "2.9.1", True)):
            with patch.object(updates, "_read", return_value=json.dumps(self.info(latest))):
                result = updates.check_latest(current)
                self.assertEqual(bool(result), expected)
                if result:
                    self.assertEqual(result, updates.Release(latest, 200, "a"*64))
        for field, value in (("prerelease", True), ("draft", True), ("tag_name", "2.10"),
                             ("tag_name", "v3.0-rc1"), ("assets", [])):
            with self.assertRaises(pkg.UpdateError):
                updates._parse_release(dict(self.info(), **{field: value}))
        for field, value in (("name", "other.zip"), ("size", -1), ("digest", "bad"),
                             ("browser_download_url", "https://github.com/other/file")):
            info = self.info()
            info["assets"][0][field] = value
            with self.assertRaises(pkg.UpdateError):
                updates._parse_release(info)

    def test_limited_api_falls_back_to_official_redirect_only(self):
        for url, valid in ((updates.WEB + "/tag/v3.0", True),
                           ("https://github.com/other/repo/releases/tag/v9.0", False),
                           (updates.WEB + "/tag/v2.10.1-beta", False)):
            with patch.object(updates, "_open", side_effect=[OSError("403"), Response(b"", url)]) as op:
                if valid:
                    self.assertEqual(updates.check_latest("2.9"), updates.Release("3.0"))
                else:
                    with self.assertRaises(pkg.UpdateError):
                        updates.check_latest("2.9")
                self.assertEqual([c.args[0] for c in op.call_args_list], [updates.API, updates.WEB + "/latest"])

    def test_untrusted_redirects(self):
        for address in ("http://github.com/test", "file:///tmp/foo", "https://github.com@host.invalid",
                        "https://github.com.invalid/repo", "https://github.com:9999/archive"):
            with self.assertRaises(pkg.UpdateError):
                updates._trusted(address)

    def test_reject_unsafe_zip_names(self):
        for path in ("_internal/../photo.png", "_internal//logs", "_internal/a\\b", "C:/program",
                     "/file", "_internal/x:stream", "_internal/aux.txt", "_internal/NUL", "_internal/file.",
                     "capture-progress/queue", "field-tags.sqlite3", "device-v1.dat", "INSTALL.txt/"):
            with self.subTest(path=path), self.assertRaises(pkg.UpdateError):
                pkg._safe_name(path)


class PackageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "采集 软件"
        self.source = Path(tmp.name) / "source"
        self.key = Ed25519PrivateKey.generate()
        verifier = patch.object(pkg, "RELEASE_PUBLIC_KEY", self.key.public_key().public_bytes_raw())
        verifier.start()
        self.addCleanup(verifier.stop)
        self.version = "2.10"
        self.stage = None
        create_app(self.root, "2.9")
        create_app(self.source, self.version)
        for name in ("capture-progress/progress.sqlite3", "field-tags-local.sqlite3", "device-v1.dat",
                     "logs/capture_log.csv", "calibration/map.bin", "自选目录/拍照.png", "photos/a.jpg",
                     "capture-issuer.pub", "user.rgb-grant", "备份.tif"):
            write(self.root / name, os.urandom(101))
        self.old = contents(self.root)
        self.prepare()

    def prepare(self, extra=None):
        self.stage = install.new_stage(self.root)
        archive = self.stage / install.ARCHIVE
        with zipfile.ZipFile(archive, "w") as bundle:
            for name, data in contents(self.source).items():
                bundle.writestr(name, data)
            if extra:
                bundle.writestr(extra, b"unexpected")
        self.digest = pkg.file_hash(archive)
        self.signature = self.key.sign(pkg.signed_message(self.version, self.digest))
        self.release = updates.Release(self.version, archive.stat().st_size, self.digest)

    def apply(self):
        install.replace_program(self.stage, self.version, self.digest, self.signature)

    def responses(self, content=None):
        meta = f"{self.digest}  {self.release.name}".encode()
        body = (self.stage / install.ARCHIVE).read_bytes() if content is None else content
        return [Response(obj, self.release.url) for obj in (meta, self.signature, body)]

    def test_download_rechecks_before_replacement_and_preserves_data(self):
        progress = Mock()
        with patch.object(updates, "_open", side_effect=self.responses()):
            pending = updates.download(self.release, self.root, threading.Event(), progress)
        self.assertEqual(contents(self.root), self.old)
        progress.assert_called()
        self.stage = pending.stage
        with patch.object(install, "launch_and_wait") as launch:
            self.apply()
        launch.assert_called_once_with(self.root, self.stage)
        self.assertEqual(contents(self.root), {**self.old, **contents(self.source)})
        self.assertFalse((self.stage / install.BACKUP).exists())

    def test_download_cancel_truncation_and_mismatched_link(self):
        for action in ("cancel", "truncated", "bad-digest", "bad-signature"):
            responses = self.responses(b"short" if action == "truncated" else None)
            if action == "bad-digest":
                responses[0] = Response(b"0"*64, self.release.url)
            if action == "bad-signature":
                responses[1] = Response(bytes(64), self.release.url)
            cancel = threading.Event()
            with patch.object(updates, "_open", side_effect=responses), self.assertRaises(pkg.UpdateError):
                updates.download(self.release, self.root, cancel, lambda *_: cancel.set())
            self.assertEqual(list(self.root.glob(".rgb-update-*")), [self.stage])
            self.assertEqual(contents(self.root), self.old)

    def test_modified_between_download_and_install(self):
        with (self.stage / install.ARCHIVE).open("ab") as f:
            f.write(b"corrupt")
        with self.assertRaisesRegex(pkg.UpdateError, "校验"):
            self.apply()
        self.assertEqual(contents(self.root), self.old)

    def test_bad_signature_wrong_version_and_downgrade(self):
        signature = self.signature
        self.signature = bytes(64)
        with self.assertRaisesRegex(pkg.UpdateError, "签名"):
            self.apply()
        self.signature = signature
        self.version = "3.0"
        with self.assertRaisesRegex(pkg.UpdateError, "签名"):
            self.apply()
        self.signature = self.key.sign(pkg.signed_message(self.version, self.digest))
        with self.assertRaisesRegex(pkg.UpdateError, "版本"):
            self.apply()
        for version in ("2.8", "2.9.0"):
            with self.assertRaises(pkg.UpdateError):
                pkg.check_installed(self.root, version)
        self.assertEqual(contents(self.root), self.old)

    def test_extra_member_case_collision_and_link_rejected_even_if_signed(self):
        link = zipfile.ZipInfo("_internal/symlink")
        link.external_attr = 0o120755 << 16
        for name in ("capture-progress/progress.sqlite3", "_internal/a/../../name",
                     "_internal/Copied.dll", "_internal/untracked", link):
            self.prepare(name)
            with self.assertRaises(pkg.UpdateError):
                self.apply()
            self.assertEqual(contents(self.root), self.old)

    def test_changed_user_files_inside_runtime_are_protected(self):
        path = self.root / pkg.INTERNAL / "我的照片.png"
        write(path, b"private")
        with self.assertRaisesRegex(pkg.UpdateError, "变化"):
            self.apply()
        self.assertEqual(path.read_bytes(), b"private")
        path.unlink()
        self.prepare()
        write(self.root / pkg.INSTALL, b"user-edited")
        with self.assertRaisesRegex(pkg.UpdateError, "变化"):
            self.apply()
        self.assertEqual((self.root / pkg.INSTALL).read_bytes(), b"user-edited")

    def test_every_partial_install_failure_rolls_back(self):
        real_move = install._move
        for failure in range(1, 7):
            moves = []
            def fail_one(src, dst):
                moves.append(src)
                if len(moves) == failure:
                    raise OSError("locked")
                real_move(src, dst)
            self.prepare()
            with patch.object(install, "_move", side_effect=fail_one), self.assertRaisesRegex(
                    pkg.UpdateError, "回退"):
                self.apply()
            self.assertEqual(contents(self.root), self.old)

    def test_failed_boot_rolls_back_hung_live_process_keeps_backup(self):
        with patch.object(install, "launch_and_wait", side_effect=OSError("failed")), self.assertRaises(
                pkg.UpdateError):
            self.apply()
        self.assertEqual(contents(self.root), self.old)
        self.prepare()
        with patch.object(install, "launch_and_wait", side_effect=install.RecoveryRequired()), self.assertRaises(
                install.RecoveryRequired):
            self.apply()
        self.assertEqual(contents(self.root), {**self.old, **contents(self.source)})
        self.assertEqual((self.stage / install.BACKUP / pkg.EXE).read_bytes(), self.old[pkg.EXE])

    def test_parent_must_exit_and_ready_signal_is_bound_to_directory(self):
        with patch.object(install, "wait_for_exit", side_effect=pkg.UpdateError()), self.assertRaises(
                pkg.UpdateError):
            install.run_after_exit(self.stage, 123, self.version, self.digest, self.signature)
        self.assertEqual(contents(self.root), self.old)
        for name in ("../bad", self.stage.name, ".rgb-update-fake", "logs"):
            self.assertIsNone(install.acknowledge_startup(self.root, ["--updated", name]))
        write(self.stage / install.BACKUP / pkg.EXE, b"old")
        self.assertEqual(install.acknowledge_startup(self.root, ["--updated", self.stage.name]), self.stage)
        self.assertTrue((self.stage / "ready").exists())
